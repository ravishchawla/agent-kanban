"""MCP client glue.

Two flavors of server are supported:

  * Legacy stdio servers from the project-level `.mcp.json` (read by
    `load_static_mcp_configs()`). Spawned as subprocesses.
  * Remote servers stored in the DB (`MCPServer` rows). Connected over
    `streamable_http` or `sse`, with optional custom headers and OAuth
    bearer-token auth.

`McpHub` accepts a list of `ServerConfig` objects at construction time and
exposes the union of their tools as an OpenAI-style tool surface.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

try:
    from mcp.client.sse import sse_client
except Exception:  # pragma: no cover
    sse_client = None  # type: ignore

try:
    from mcp.client.streamable_http import streamablehttp_client
except Exception:  # pragma: no cover
    streamablehttp_client = None  # type: ignore

log = logging.getLogger("agent-kanban.mcp")

STATIC_CONFIG_PATH = Path(__file__).resolve().parent.parent / ".mcp.json"
ENV_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def _expand_env(value: str) -> str:
    return ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)


def _sanitize_name(name: str) -> str:
    """OpenAI tool names must match ^[a-zA-Z0-9_-]{1,64}$."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:64]


# ---------- Server configs ----------

@dataclass
class StdioServerConfig:
    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class RemoteServerConfig:
    name: str
    transport: str   # "http" | "sse"
    url: str
    headers: dict[str, str] = field(default_factory=dict)


ServerConfig = StdioServerConfig | RemoteServerConfig


def load_static_mcp_configs() -> list[StdioServerConfig]:
    """Load the legacy project-level .mcp.json into stdio configs."""
    if not STATIC_CONFIG_PATH.exists():
        return []
    try:
        raw = json.loads(STATIC_CONFIG_PATH.read_text()).get("mcpServers", {}) or {}
    except json.JSONDecodeError as e:
        log.error("Bad .mcp.json: %s", e)
        return []
    out: list[StdioServerConfig] = []
    for name, cfg in raw.items():
        env_overrides = {k: _expand_env(v) for k, v in (cfg.get("env") or {}).items()}
        missing = [k for k, v in env_overrides.items() if not v]
        if missing:
            log.warning("MCP server '%s' missing env: %s — skipping", name, missing)
            continue
        out.append(StdioServerConfig(
            name=name,
            command=cfg["command"],
            args=cfg.get("args", []),
            env=env_overrides,
        ))
    return out


def remote_config_from_db(row) -> RemoteServerConfig:
    """Build a RemoteServerConfig from an MCPServer SQLAlchemy row, including
    OAuth bearer token if present and not expired."""
    headers: dict[str, str] = {}
    try:
        headers.update(json.loads(row.headers_json or "{}") or {})
    except json.JSONDecodeError:
        log.warning("Bad headers_json for MCP server %s", row.name)
    if row.oauth_access_token:
        # Skip if expired; the OAuth helper is responsible for refreshing first.
        if row.oauth_expires_at and row.oauth_expires_at <= datetime.utcnow():
            log.warning("OAuth token for %s is expired; refresh it first", row.name)
        else:
            headers["Authorization"] = f"Bearer {row.oauth_access_token}"
    return RemoteServerConfig(
        name=row.name,
        transport=row.transport,
        url=row.url,
        headers=headers,
    )


# ---------- Hub ----------

class McpHub:
    """Connect to all given servers and expose their tools as a single surface."""

    def __init__(self, configs: list[ServerConfig]) -> None:
        self.configs = configs
        self.sessions: dict[str, ClientSession] = {}
        # tool_id -> (server_name, real_tool_name)
        self.tool_owner: dict[str, tuple[str, str]] = {}
        self._stack: AsyncExitStack | None = None

    async def __aenter__(self) -> "McpHub":
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        for cfg in self.configs:
            try:
                if isinstance(cfg, StdioServerConfig):
                    await self._connect_stdio(cfg)
                else:
                    await self._connect_remote(cfg)
            except Exception as e:
                log.warning("Failed to start MCP server '%s': %s", cfg.name, e)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        assert self._stack is not None
        await self._stack.__aexit__(exc_type, exc, tb)

    async def _connect_stdio(self, cfg: StdioServerConfig) -> None:
        params = StdioServerParameters(
            command=cfg.command,
            args=cfg.args,
            env={**os.environ, **cfg.env},
        )
        assert self._stack is not None
        read, write = await self._stack.enter_async_context(stdio_client(params))
        session = await self._stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        self.sessions[cfg.name] = session
        log.info("MCP server '%s' (stdio) started", cfg.name)

    async def _connect_remote(self, cfg: RemoteServerConfig) -> None:
        if cfg.transport == "http":
            if streamablehttp_client is None:
                raise RuntimeError("streamablehttp_client not available; upgrade `mcp`.")
            ctx = streamablehttp_client(cfg.url, headers=cfg.headers or None)
        elif cfg.transport == "sse":
            if sse_client is None:
                raise RuntimeError("sse_client not available; upgrade `mcp`.")
            ctx = sse_client(cfg.url, headers=cfg.headers or None)
        else:
            raise ValueError(f"unknown transport: {cfg.transport}")

        assert self._stack is not None
        streams = await self._stack.enter_async_context(ctx)
        # Streamable HTTP yields (read, write, close); SSE yields (read, write).
        read, write = streams[0], streams[1]
        session = await self._stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        self.sessions[cfg.name] = session
        log.info("MCP server '%s' (%s) connected", cfg.name, cfg.transport)

    async def list_openai_tools(self) -> list[dict]:
        """Build the `tools` array for an OpenAI-style chat completion call."""
        tools: list[dict] = []
        self.tool_owner.clear()
        for server_name, session in self.sessions.items():
            try:
                result = await session.list_tools()
            except Exception as e:
                log.warning("list_tools failed for %s: %s", server_name, e)
                continue
            for t in result.tools:
                tool_id = _sanitize_name(f"{server_name}__{t.name}")
                self.tool_owner[tool_id] = (server_name, t.name)
                tools.append({
                    "type": "function",
                    "function": {
                        "name": tool_id,
                        "description": (t.description or "")[:1024],
                        "parameters": t.inputSchema or {"type": "object", "properties": {}},
                    },
                })
        return tools

    async def call_tool(self, tool_id: str, arguments: dict[str, Any]) -> str:
        # Forgive sloppy names from smaller models that double-prefix or
        # mangle the separator (e.g. Qwen emits "brave-search__brave-search__foo"
        # when the real id is "brave-search__foo"). Try a unique suffix match.
        if tool_id not in self.tool_owner:
            candidates = [t for t in self.tool_owner if tool_id.endswith(t)]
            if len(candidates) == 1:
                log.info("Resolved sloppy tool name %r → %r", tool_id, candidates[0])
                tool_id = candidates[0]
            else:
                # Try matching by the trailing "__realtool" suffix.
                tail = tool_id.split("__")[-1]
                tail_matches = [t for t in self.tool_owner if t.split("__")[-1] == tail]
                if len(tail_matches) == 1:
                    log.info("Resolved tool by tail %r → %r", tool_id, tail_matches[0])
                    tool_id = tail_matches[0]
                else:
                    return f"[error] unknown tool: {tool_id}"
        server_name, real_name = self.tool_owner[tool_id]
        session = self.sessions[server_name]
        try:
            result = await session.call_tool(real_name, arguments)
        except Exception as e:
            return f"[tool error] {e}"
        chunks: list[str] = []
        for c in (result.content or []):
            text = getattr(c, "text", None)
            chunks.append(text if text is not None else str(c))
        out = "\n".join(chunks).strip()
        if result.isError:
            out = f"[tool reported error]\n{out}"
        return out or "(empty)"


# ---------- Convenience: list_tools_only ----------

async def probe_remote(cfg: RemoteServerConfig, timeout_s: float = 15.0
                       ) -> tuple[int, list[str], str]:
    """Connect briefly to a remote server and return (tool_count, tool_names, error_or_empty)."""
    import asyncio as _asyncio

    async def _do() -> tuple[int, list[str], str]:
        async with McpHub([cfg]) as hub:
            tools = await hub.list_openai_tools()
            names = [t["function"]["name"] for t in tools]
            return len(tools), names, ""

    try:
        return await _asyncio.wait_for(_do(), timeout=timeout_s)
    except _asyncio.TimeoutError:
        return 0, [], f"Timed out after {timeout_s}s. Check the URL is reachable."
    except _asyncio.CancelledError:
        return 0, [], "Connection failed — check the URL, transport, and headers."
    except Exception as e:  # noqa: BLE001
        return 0, [], f"{type(e).__name__}: {e}"


async def list_tools_remote(cfg: RemoteServerConfig, timeout_s: float = 15.0
                            ) -> tuple[list[dict], str]:
    """Connect to a remote server and return its raw tool descriptors (name +
    description + inputSchema), or an error string if the connection failed."""
    import asyncio as _asyncio

    async def _do() -> list[dict]:
        async with McpHub([cfg]) as hub:
            session = hub.sessions.get(cfg.name)
            if not session:
                raise RuntimeError("session not initialized")
            result = await session.list_tools()
            return [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": t.inputSchema or None,
                }
                for t in result.tools
            ]

    try:
        return await _asyncio.wait_for(_do(), timeout=timeout_s), ""
    except _asyncio.TimeoutError:
        return [], f"Timed out after {timeout_s}s."
    except _asyncio.CancelledError:
        return [], "Connection failed — check URL, transport, and headers."
    except Exception as e:  # noqa: BLE001
        return [], f"{type(e).__name__}: {e}"
