"""OAuth 2.0 + Dynamic Client Registration helpers for MCP servers.

Implements the bare-minimum subset needed to let users authenticate against
a remote MCP server that requires OAuth:

  1. Discovery — fetch the server's OAuth authorization-server metadata
     (RFC 8414) from `<host>/.well-known/oauth-authorization-server`.
  2. Dynamic Client Registration — POST to `registration_endpoint` to get a
     client_id (RFC 7591). Cached on the MCPServer row.
  3. Authorization Code Flow with PKCE — build the authorization URL, hand it
     back to the frontend to open in a browser, then handle the redirect
     callback to exchange the code for tokens.
  4. Refresh — when the access token is near expiry, exchange the refresh
     token for a new one.

State that lives only between "start" and "callback" (the `code_verifier` and
expected `state` value) is kept in a process-local dict. Restart-resilience
isn't important for a single-user dev tool; user just re-clicks "Authenticate".
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from .db import MCPServer, get_session

log = logging.getLogger("agent-kanban.mcp.oauth")

CLIENT_NAME = "Agent Kanban"
SCOPE = "mcp"
DISCOVERY_PATH = "/.well-known/oauth-authorization-server"


@dataclass
class _PendingFlow:
    server_id: int
    code_verifier: str
    redirect_uri: str


# state -> _PendingFlow. Cleared on callback or by TTL (left implicit).
_pending: dict[str, _PendingFlow] = {}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_pkce() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def _origin(url: str) -> str:
    """Return scheme://host[:port] from a full URL."""
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def discover_metadata(server_url: str) -> dict:
    """Fetch /.well-known/oauth-authorization-server from the server's origin."""
    discovery_url = _origin(server_url) + DISCOVERY_PATH
    log.info("OAuth discovery: GET %s", discovery_url)
    r = httpx.get(discovery_url, timeout=15)
    r.raise_for_status()
    meta = r.json()
    for required in ("authorization_endpoint", "token_endpoint"):
        if not meta.get(required):
            raise RuntimeError(f"OAuth metadata missing '{required}'")
    return meta


def register_client(meta: dict, redirect_uri: str) -> dict:
    """Dynamic Client Registration. Returns the registration response (with
    client_id and possibly client_secret)."""
    reg_endpoint = meta.get("registration_endpoint")
    if not reg_endpoint:
        raise RuntimeError(
            "Server does not advertise a registration_endpoint. "
            "DCR is required for v1; static client config is not yet supported."
        )
    body = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",  # PKCE-public client
        "scope": SCOPE,
    }
    log.info("OAuth DCR: POST %s", reg_endpoint)
    r = httpx.post(reg_endpoint, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def build_authorization_url(meta: dict, client_id: str, redirect_uri: str,
                            state: str, code_challenge: str,
                            scope: str = SCOPE) -> str:
    qs = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "scope": scope,
    })
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    return f"{meta['authorization_endpoint']}{sep}{qs}"


def exchange_code(meta: dict, client_id: str, client_secret: str | None,
                  code: str, code_verifier: str, redirect_uri: str) -> dict:
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client_secret:
        body["client_secret"] = client_secret
    log.info("OAuth code exchange: POST %s", meta["token_endpoint"])
    r = httpx.post(meta["token_endpoint"], data=body, timeout=15,
                   headers={"Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def refresh_token_pair(meta: dict, client_id: str, client_secret: str | None,
                       refresh_token: str) -> dict:
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        body["client_secret"] = client_secret
    log.info("OAuth refresh: POST %s", meta["token_endpoint"])
    r = httpx.post(meta["token_endpoint"], data=body, timeout=15,
                   headers={"Accept": "application/json"})
    r.raise_for_status()
    return r.json()


# ---------- High-level flows used by the API layer ----------

def start_flow(server_id: int, redirect_uri: str) -> str:
    """Discover + register (if needed) + return the authorization URL.
    The caller stores nothing extra; we hold the PKCE verifier in `_pending`."""
    s = get_session()
    try:
        m = s.get(MCPServer, server_id)
        if not m:
            raise RuntimeError("MCP server not found")

        if m.oauth_metadata_json:
            meta = json.loads(m.oauth_metadata_json)
        else:
            meta = discover_metadata(m.url)
            m.oauth_metadata_json = json.dumps(meta)

        if not m.oauth_client_id:
            reg = register_client(meta, redirect_uri)
            m.oauth_client_id = reg.get("client_id")
            m.oauth_client_secret = reg.get("client_secret")
            if not m.oauth_client_id:
                raise RuntimeError("Registration did not return client_id")

        s.commit()

        verifier, challenge = _make_pkce()
        state = _b64url(secrets.token_bytes(16))
        _pending[state] = _PendingFlow(
            server_id=server_id, code_verifier=verifier, redirect_uri=redirect_uri,
        )
        url = build_authorization_url(
            meta, m.oauth_client_id, redirect_uri, state, challenge,
        )
        return url
    finally:
        s.close()


def handle_callback(code: str, state: str) -> int:
    """Exchange code for tokens and save them. Returns the server_id."""
    pending = _pending.pop(state, None)
    if not pending:
        raise RuntimeError("Unknown or expired OAuth state")
    s = get_session()
    try:
        m = s.get(MCPServer, pending.server_id)
        if not m:
            raise RuntimeError("MCP server not found")
        meta = json.loads(m.oauth_metadata_json or "{}")
        token_resp = exchange_code(
            meta, m.oauth_client_id, m.oauth_client_secret,
            code, pending.code_verifier, pending.redirect_uri,
        )
        _save_tokens(m, token_resp)
        s.commit()
        return m.id
    finally:
        s.close()


def ensure_fresh_token(m: MCPServer, leeway_seconds: int = 60) -> None:
    """If the token is expired (or close to it), refresh in place. No-op if
    no refresh_token, or if the token isn't expiring soon. Caller commits."""
    if not m.oauth_refresh_token or not m.oauth_metadata_json:
        return
    if m.oauth_expires_at and m.oauth_expires_at > datetime.utcnow() + timedelta(seconds=leeway_seconds):
        return
    meta = json.loads(m.oauth_metadata_json)
    try:
        token_resp = refresh_token_pair(
            meta, m.oauth_client_id, m.oauth_client_secret, m.oauth_refresh_token,
        )
    except Exception as e:
        log.warning("Refresh failed for MCP server %s: %s", m.name, e)
        return
    _save_tokens(m, token_resp)


def refresh_if_expired_by_id(server_id: int) -> None:
    """Open a session, refresh the server's token if expired, and commit."""
    s = get_session()
    try:
        m = s.get(MCPServer, server_id)
        if not m:
            return
        ensure_fresh_token(m)
        s.commit()
    finally:
        s.close()


def _save_tokens(m: MCPServer, token_resp: dict) -> None:
    m.oauth_access_token = token_resp.get("access_token")
    if token_resp.get("refresh_token"):
        m.oauth_refresh_token = token_resp["refresh_token"]
    expires_in = token_resp.get("expires_in")
    if isinstance(expires_in, int):
        m.oauth_expires_at = datetime.utcnow() + timedelta(seconds=expires_in)
    else:
        m.oauth_expires_at = None
