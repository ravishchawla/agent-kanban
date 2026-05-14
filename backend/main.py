from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

import asyncio
import json as _json

from fastapi import FastAPI, HTTPException, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from fastapi import Request
from fastapi.responses import HTMLResponse

from . import config
from .db import Task, Note, CronJob, MCPServer, init_db, get_session
from .mcp_client import remote_config_from_db, probe_remote, list_tools_remote
from .mcp_oauth import start_flow as oauth_start_flow, handle_callback as oauth_handle_callback
from .scheduler import (
    start_scheduler, stop_scheduler, run_tick_now,
    register_cron_job, unregister_cron_job, run_cron_now, validate_schedule,
    next_run_time as _next_run_time,
)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _ensure_kanban_wiki_server_row()
    start_scheduler()
    from .workers import start_workers, stop_workers
    start_workers()
    # FastMCP's mounted apps have lifespans that start their session managers.
    # FastAPI doesn't run mounted-app lifespans automatically, so we run them here.
    from .wiki_mcp import mcp_asgi_app as _wiki_mcp
    from .local_tools_mcp import mcp_asgi_app as _local_mcp
    async with _wiki_mcp.router.lifespan_context(_wiki_mcp):
        async with _local_mcp.router.lifespan_context(_local_mcp):
            yield
    stop_workers()
    stop_scheduler()


def _ensure_kanban_wiki_server_row() -> None:
    """Idempotently ensure MCPServer rows exist for our built-in servers
    (kanban-wiki + local-tools), so they show up in Settings and can be
    attached to any task. Streamable-HTTP mounts require trailing slashes."""
    builtins = [
        ("kanban-wiki", "http://127.0.0.1:8770/mcp/"),
        ("local-tools", "http://127.0.0.1:8770/mcp-local/"),
    ]
    s = get_session()
    try:
        from .db import MCPServer
        for name, url in builtins:
            existing = s.query(MCPServer).filter_by(name=name).first()
            headers = _json.dumps({"X-API-KEY": KANBAN_WIKI_API_KEY})
            if existing:
                existing.transport = "http"
                existing.url = url
                existing.headers_json = headers
            else:
                s.add(MCPServer(
                    name=name, transport="http", url=url,
                    headers_json=headers, enabled=True,
                ))
        s.commit()
    finally:
        s.close()


app = FastAPI(title="Agent Kanban", lifespan=lifespan)


# ---------- Built-in kanban-wiki MCP server (mounted at /mcp) ----------

KANBAN_WIKI_API_KEY = "P1edPip3r"


@app.middleware("http")
async def _builtin_mcp_auth(request: Request, call_next):
    p = request.url.path
    if (p == "/mcp" or p.startswith("/mcp/")
            or p == "/mcp-local" or p.startswith("/mcp-local/")):
        if request.headers.get("x-api-key") != KANBAN_WIKI_API_KEY:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)


from .wiki_mcp import mcp_asgi_app as _kanban_wiki_mcp_app  # noqa: E402
from .local_tools_mcp import mcp_asgi_app as _local_tools_mcp_app  # noqa: E402
app.mount("/mcp", _kanban_wiki_mcp_app)
app.mount("/mcp-local", _local_tools_mcp_app)


# ---------- Pydantic schemas ----------

class TaskCreateIn(BaseModel):
    title: str
    description: str = ""
    assignee: str = "human"
    created_by: str = "human"  # "human" or agent name
    parent_task_id: Optional[int] = None
    mcp_server_ids: list[int] = []
    native_tools: list[str] = []
    category: str = ""
    model: str = ""
    kind: str = "task"


class TaskUpdateIn(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    assignee: Optional[str] = None
    mcp_server_ids: Optional[list[int]] = None
    native_tools: Optional[list[str]] = None
    category: Optional[str] = None
    model: Optional[str] = None


class NoteIn(BaseModel):
    author: str = "human"
    body: str


class CronJobIn(BaseModel):
    title: str
    description: str = ""
    assignee: str
    schedule_kind: str  # "interval" | "cron"
    schedule_value: str
    enabled: bool = True
    mcp_server_ids: list[int] = []
    native_tools: list[str] = []
    category: str = ""
    model: str = ""


class CronJobUpdateIn(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    assignee: Optional[str] = None
    schedule_kind: Optional[str] = None
    schedule_value: Optional[str] = None
    enabled: Optional[bool] = None
    mcp_server_ids: Optional[list[int]] = None
    native_tools: Optional[list[str]] = None
    category: Optional[str] = None
    model: Optional[str] = None


class MCPServerIn(BaseModel):
    name: str
    transport: str  # "http" | "sse"
    url: str
    headers: dict[str, str] = {}
    enabled: bool = True


class MCPServerUpdateIn(BaseModel):
    name: Optional[str] = None
    transport: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[dict[str, str]] = None
    enabled: Optional[bool] = None


def cron_to_dict(c: CronJob) -> dict:
    try:
        nt = _json.loads(c.native_tools_json or "[]")
    except _json.JSONDecodeError:
        nt = []
    nrt = _next_run_time(c.id)
    return {
        "id": c.id,
        "title": c.title,
        "description": c.description,
        "assignee": c.assignee,
        "schedule_kind": c.schedule_kind,
        "schedule_value": c.schedule_value,
        "enabled": c.enabled,
        "mcp_server_ids": [m.id for m in c.mcp_servers],
        "native_tools": nt,
        "category": c.category or "",
        "model": c.model or "",
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        "last_fired_at": c.last_fired_at.isoformat() if c.last_fired_at else None,
        "next_run_at": nrt.isoformat() if nrt else None,
    }


def mcp_to_dict(m: MCPServer) -> dict:
    try:
        headers = _json.loads(m.headers_json or "{}")
    except _json.JSONDecodeError:
        headers = {}
    return {
        "id": m.id,
        "name": m.name,
        "transport": m.transport,
        "url": m.url,
        "headers": headers,
        "enabled": m.enabled,
        "oauth": {
            "configured": bool(m.oauth_client_id),
            "has_token": bool(m.oauth_access_token),
            "expires_at": m.oauth_expires_at.isoformat() if m.oauth_expires_at else None,
        },
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "updated_at": m.updated_at.isoformat() if m.updated_at else None,
    }


def task_to_dict(t: Task) -> dict:
    try:
        nt = _json.loads(t.native_tools_json or "[]")
    except _json.JSONDecodeError:
        nt = []
    try:
        usage = _json.loads(t.usage_json) if t.usage_json else None
    except _json.JSONDecodeError:
        usage = None
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "status": t.status,
        "assignee": t.assignee,
        "created_by": t.created_by,
        "parent_task_id": t.parent_task_id,
        "mcp_server_ids": [m.id for m in t.mcp_servers],
        "native_tools": nt,
        "cost_usd": t.cost_usd,
        "usage": usage,
        "category": t.category or "",
        "wiki_path": t.wiki_path,
        "model": t.model or "",
        "kind": t.kind or "task",
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        "started_at": t.started_at.isoformat() if t.started_at else None,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "notes": [
            {"id": n.id, "author": n.author, "body": n.body,
             "created_at": n.created_at.isoformat()}
            for n in t.notes
        ],
    }


def _resolve_mcp_servers(s: Session, ids: list[int]) -> list[MCPServer]:
    if not ids:
        return []
    rows = s.execute(select(MCPServer).where(MCPServer.id.in_(ids))).scalars().all()
    found_ids = {r.id for r in rows}
    missing = [i for i in ids if i not in found_ids]
    if missing:
        raise HTTPException(400, f"Unknown MCP server id(s): {missing}")
    return list(rows)


# ---------- DB session dep ----------

def db_session():
    s = get_session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# ---------- Agent / config endpoints ----------

@app.get("/api/agents")
def list_agents():
    return {
        name: {
            "type": a.get("type"),
            "tier": a.get("tier"),
            "description": a.get("description", ""),
            "native_tools": a.get("native_tools") or [],
            "available_models": a.get("available_models") or [],
            "default_model": a.get("default_model") or "",
        }
        for name, a in config.agent_registry().items()
    }


@app.get("/api/config")
def get_config():
    return {"tick_minutes": config.tick_minutes()}


# ---------- Task endpoints ----------

@app.get("/api/tasks")
def list_tasks(s: Session = Depends(db_session)):
    rows = s.execute(select(Task).order_by(Task.created_at.desc())).scalars().all()
    return [task_to_dict(t) for t in rows]


@app.post("/api/tasks")
def create_task(payload: TaskCreateIn, s: Session = Depends(db_session)):
    if not config.agent_exists(payload.assignee):
        raise HTTPException(400, f"Unknown assignee: {payload.assignee}")

    # Cost protection: agents may only spawn to assignees they've been
    # explicitly granted (via can_spawn_to: in agents.yml). `human` is
    # always permitted as an escape hatch for follow-ups needing review.
    if payload.created_by != "human":
        if not config.agent_exists(payload.created_by):
            raise HTTPException(400, f"Unknown creator agent: {payload.created_by}")
        allowed = config.allowed_spawn_targets(payload.created_by)
        if payload.assignee != "human" and payload.assignee not in allowed:
            raise HTTPException(
                403,
                f"Agent '{payload.created_by}' may not spawn to "
                f"'{payload.assignee}'. Allowed: {', '.join(allowed) or 'none'}."
            )

    t = Task(
        title=payload.title,
        description=payload.description,
        assignee=payload.assignee,
        created_by=payload.created_by,
        parent_task_id=payload.parent_task_id,
    )
    if payload.mcp_server_ids:
        t.mcp_servers = _resolve_mcp_servers(s, payload.mcp_server_ids)
    if payload.native_tools:
        t.native_tools_json = _json.dumps(payload.native_tools)
    if payload.category:
        t.category = payload.category.strip()
    if payload.model:
        t.model = payload.model.strip()
    if payload.kind in ("task", "epic"):
        t.kind = payload.kind
    s.add(t)
    s.flush()
    return task_to_dict(t)


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int, s: Session = Depends(db_session)):
    t = s.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    return task_to_dict(t)


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskUpdateIn, s: Session = Depends(db_session)):
    t = s.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")

    if payload.title is not None:
        t.title = payload.title
    if payload.description is not None:
        t.description = payload.description
    if payload.assignee is not None:
        if not config.agent_exists(payload.assignee):
            raise HTTPException(400, f"Unknown assignee: {payload.assignee}")
        t.assignee = payload.assignee
    if payload.mcp_server_ids is not None:
        t.mcp_servers = _resolve_mcp_servers(s, payload.mcp_server_ids)
    if payload.native_tools is not None:
        t.native_tools_json = _json.dumps(payload.native_tools)
    if payload.category is not None:
        t.category = payload.category.strip()
    if payload.model is not None:
        t.model = payload.model.strip()
    if payload.status is not None:
        if payload.status not in ("todo", "in_progress", "done", "failed", "archived"):
            raise HTTPException(400, f"Invalid status: {payload.status}")
        prev = t.status
        t.status = payload.status
        if payload.status == "in_progress" and not t.started_at:
            t.started_at = datetime.utcnow()
        if payload.status in ("done", "failed") and not t.completed_at:
            t.completed_at = datetime.utcnow()
        if payload.status == "todo":
            t.started_at = None
            t.completed_at = None
    return task_to_dict(t)


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int, s: Session = Depends(db_session)):
    t = s.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    wiki_path = t.wiki_path
    s.delete(t)
    s.flush()
    if wiki_path:
        from .wiki import WIKI_DIR, regenerate_index
        try:
            (WIKI_DIR / wiki_path).unlink(missing_ok=True)
        except Exception:
            pass
        s.commit()  # ensure deletion is durable before regen reads the table
        regenerate_index()
    return {"ok": True}


@app.post("/api/tasks/{task_id}/notes")
def add_note(task_id: int, payload: NoteIn, s: Session = Depends(db_session)):
    t = s.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    n = Note(task_id=task_id, author=payload.author, body=payload.body)
    s.add(n)
    s.flush()
    return {"id": n.id, "author": n.author, "body": n.body,
            "created_at": n.created_at.isoformat()}


# ---------- Scheduler control / workers ----------

@app.post("/api/tick")
def manual_tick():
    """Wake the worker pool so any queued tasks are picked up immediately."""
    run_tick_now()
    return {"dispatched_task_ids": []}


@app.get("/api/workers")
def get_workers():
    from .workers import workers_snapshot
    return {"workers": workers_snapshot()}


@app.post("/api/workers/wake")
def wake_workers():
    from .workers import wake_all
    wake_all()
    return {"ok": True}


# ---------- Cron job endpoints ----------

@app.get("/api/crons")
def list_crons(s: Session = Depends(db_session)):
    rows = s.execute(select(CronJob).order_by(CronJob.created_at.desc())).scalars().all()
    return [cron_to_dict(c) for c in rows]


@app.post("/api/crons")
def create_cron(payload: CronJobIn, s: Session = Depends(db_session)):
    if not config.agent_exists(payload.assignee):
        raise HTTPException(400, f"Unknown assignee: {payload.assignee}")
    if payload.schedule_kind not in ("interval", "cron"):
        raise HTTPException(400, "schedule_kind must be 'interval' or 'cron'")
    try:
        validate_schedule(payload.schedule_kind, payload.schedule_value)
    except ValueError as e:
        raise HTTPException(400, str(e))

    c = CronJob(
        title=payload.title,
        description=payload.description,
        assignee=payload.assignee,
        schedule_kind=payload.schedule_kind,
        schedule_value=payload.schedule_value,
        enabled=payload.enabled,
    )
    if payload.mcp_server_ids:
        c.mcp_servers = _resolve_mcp_servers(s, payload.mcp_server_ids)
    if payload.native_tools:
        c.native_tools_json = _json.dumps(payload.native_tools)
    if payload.category:
        c.category = payload.category.strip()
    if payload.model:
        c.model = payload.model.strip()
    s.add(c)
    s.flush()
    s.commit()
    register_cron_job(c)
    return cron_to_dict(c)


@app.patch("/api/crons/{cron_id}")
def update_cron(cron_id: int, payload: CronJobUpdateIn, s: Session = Depends(db_session)):
    c = s.get(CronJob, cron_id)
    if not c:
        raise HTTPException(404, "Cron job not found")

    if payload.title is not None:
        c.title = payload.title
    if payload.description is not None:
        c.description = payload.description
    if payload.assignee is not None:
        if not config.agent_exists(payload.assignee):
            raise HTTPException(400, f"Unknown assignee: {payload.assignee}")
        c.assignee = payload.assignee
    if payload.schedule_kind is not None:
        if payload.schedule_kind not in ("interval", "cron"):
            raise HTTPException(400, "schedule_kind must be 'interval' or 'cron'")
        c.schedule_kind = payload.schedule_kind
    if payload.schedule_value is not None:
        c.schedule_value = payload.schedule_value
    if payload.schedule_kind is not None or payload.schedule_value is not None:
        try:
            validate_schedule(c.schedule_kind, c.schedule_value)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if payload.enabled is not None:
        c.enabled = payload.enabled
    if payload.mcp_server_ids is not None:
        c.mcp_servers = _resolve_mcp_servers(s, payload.mcp_server_ids)
    if payload.native_tools is not None:
        c.native_tools_json = _json.dumps(payload.native_tools)
    if payload.category is not None:
        c.category = payload.category.strip()
    if payload.model is not None:
        c.model = payload.model.strip()

    s.flush()
    s.commit()
    if c.enabled:
        register_cron_job(c)
    else:
        unregister_cron_job(c.id)
    return cron_to_dict(c)


@app.delete("/api/crons/{cron_id}")
def delete_cron(cron_id: int, s: Session = Depends(db_session)):
    c = s.get(CronJob, cron_id)
    if not c:
        raise HTTPException(404, "Cron job not found")
    unregister_cron_job(c.id)
    s.delete(c)
    return {"ok": True}


@app.post("/api/crons/{cron_id}/run")
def run_cron(cron_id: int, s: Session = Depends(db_session)):
    c = s.get(CronJob, cron_id)
    if not c:
        raise HTTPException(404, "Cron job not found")
    run_cron_now(cron_id)
    return {"ok": True}


# ---------- MCP server endpoints ----------

@app.get("/api/mcp-servers")
def list_mcp_servers(s: Session = Depends(db_session)):
    rows = s.execute(select(MCPServer).order_by(MCPServer.name)).scalars().all()
    return [mcp_to_dict(m) for m in rows]


@app.post("/api/mcp-servers")
def create_mcp_server(payload: MCPServerIn, s: Session = Depends(db_session)):
    if payload.transport not in ("http", "sse"):
        raise HTTPException(400, "transport must be 'http' or 'sse'")
    if not payload.name.strip():
        raise HTTPException(400, "name is required")
    if not payload.url.strip():
        raise HTTPException(400, "url is required")
    existing = s.execute(select(MCPServer).where(MCPServer.name == payload.name)).scalar_one_or_none()
    if existing:
        raise HTTPException(400, f"MCP server '{payload.name}' already exists")
    m = MCPServer(
        name=payload.name,
        transport=payload.transport,
        url=payload.url,
        headers_json=_json.dumps(payload.headers or {}),
        enabled=payload.enabled,
    )
    s.add(m)
    s.flush()
    return mcp_to_dict(m)


@app.patch("/api/mcp-servers/{server_id}")
def update_mcp_server(server_id: int, payload: MCPServerUpdateIn,
                      s: Session = Depends(db_session)):
    m = s.get(MCPServer, server_id)
    if not m:
        raise HTTPException(404, "MCP server not found")
    if payload.name is not None:
        if not payload.name.strip():
            raise HTTPException(400, "name cannot be empty")
        clash = s.execute(select(MCPServer).where(
            MCPServer.name == payload.name, MCPServer.id != server_id
        )).scalar_one_or_none()
        if clash:
            raise HTTPException(400, f"MCP server '{payload.name}' already exists")
        m.name = payload.name
    if payload.transport is not None:
        if payload.transport not in ("http", "sse"):
            raise HTTPException(400, "transport must be 'http' or 'sse'")
        m.transport = payload.transport
    if payload.url is not None:
        if not payload.url.strip():
            raise HTTPException(400, "url cannot be empty")
        m.url = payload.url
    if payload.headers is not None:
        m.headers_json = _json.dumps(payload.headers)
    if payload.enabled is not None:
        m.enabled = payload.enabled
    return mcp_to_dict(m)


@app.delete("/api/mcp-servers/{server_id}")
def delete_mcp_server(server_id: int, s: Session = Depends(db_session)):
    m = s.get(MCPServer, server_id)
    if not m:
        raise HTTPException(404, "MCP server not found")
    s.delete(m)
    return {"ok": True}


@app.post("/api/mcp-servers/{server_id}/test")
def test_mcp_server(server_id: int, s: Session = Depends(db_session)):
    m = s.get(MCPServer, server_id)
    if not m:
        raise HTTPException(404, "MCP server not found")
    cfg = remote_config_from_db(m)
    count, names, error = asyncio.run(probe_remote(cfg))
    return {"ok": not error, "tool_count": count, "tool_names": names[:50], "error": error}


class MCPVerifyIn(BaseModel):
    transport: str
    url: str
    headers: dict[str, str] = {}


@app.post("/api/mcp-servers/verify")
def verify_mcp_connection(payload: MCPVerifyIn):
    """Probe an MCP server using ad-hoc form values, before it's saved.
    Returns the list of tools the server exposes so the user can see it works."""
    if payload.transport not in ("http", "sse"):
        raise HTTPException(400, "transport must be 'http' or 'sse'")
    if not payload.url.strip():
        raise HTTPException(400, "url is required")
    from .mcp_client import RemoteServerConfig
    cfg = RemoteServerConfig(
        name="(verify)",
        transport=payload.transport,
        url=payload.url,
        headers=dict(payload.headers or {}),
    )
    count, names, error = asyncio.run(probe_remote(cfg))
    return {"ok": not error, "tool_count": count, "tool_names": names[:100], "error": error}


# ---------- Tools listing (all servers) ----------

@app.get("/api/tools")
async def list_all_tools(s: Session = Depends(db_session)):
    """Probe every enabled MCP server in parallel and return their tools,
    grouped by server. Slow-ish (one network call per server) so the UI
    should show a loading state while this runs."""
    rows = s.execute(select(MCPServer).where(MCPServer.enabled == True)).scalars().all()  # noqa: E712
    configs = [(m, remote_config_from_db(m)) for m in rows]

    async def _probe(item):
        m, cfg = item
        tools, error = await list_tools_remote(cfg)
        return {
            "id": m.id,
            "name": m.name,
            "transport": m.transport,
            "url": m.url,
            "tools": tools,
            "error": error,
        }

    if not configs:
        return {"servers": []}
    results = await asyncio.gather(*(_probe(c) for c in configs))
    # Sort by server name for stable rendering.
    results.sort(key=lambda r: r["name"].lower())
    return {"servers": results}


# ---------- OAuth (Dynamic Client Registration) ----------

def _oauth_redirect_uri(request: Request) -> str:
    # http://127.0.0.1:8770/api/mcp-oauth/callback
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/mcp-oauth/callback"


@app.post("/api/mcp-servers/{server_id}/oauth/start")
def oauth_start(server_id: int, request: Request, s: Session = Depends(db_session)):
    m = s.get(MCPServer, server_id)
    if not m:
        raise HTTPException(404, "MCP server not found")
    try:
        url = oauth_start_flow(server_id, _oauth_redirect_uri(request))
    except Exception as e:
        raise HTTPException(400, f"OAuth start failed: {e}")
    return {"authorization_url": url}


@app.post("/api/mcp-servers/{server_id}/oauth/clear")
def oauth_clear(server_id: int, s: Session = Depends(db_session)):
    m = s.get(MCPServer, server_id)
    if not m:
        raise HTTPException(404, "MCP server not found")
    m.oauth_access_token = None
    m.oauth_refresh_token = None
    m.oauth_expires_at = None
    # Keep client_id/secret/metadata so user can re-auth without re-registering.
    return mcp_to_dict(m)


@app.get("/api/mcp-oauth/callback")
def oauth_callback(code: str | None = None, state: str | None = None,
                   error: str | None = None, error_description: str | None = None):
    if error:
        body = f"<h2>OAuth error</h2><p>{error}: {error_description or ''}</p>"
        return HTMLResponse(_close_page(body), status_code=400)
    if not code or not state:
        return HTMLResponse(_close_page("<h2>Missing code or state.</h2>"), status_code=400)
    try:
        oauth_handle_callback(code, state)
    except Exception as e:
        return HTMLResponse(
            _close_page(f"<h2>Callback failed</h2><p>{e}</p>"),
            status_code=400,
        )
    return HTMLResponse(_close_page(
        "<h2 style='color:#16a34a;'>✓ Authenticated</h2>"
        "<p>You can close this tab and return to Agent Kanban.</p>"
    ))


def _close_page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>Agent Kanban — OAuth</title>
<style>body{{font-family:-apple-system,BlinkMacSystemFont,sans-serif;
  text-align:center;padding:48px 20px;color:#1a1d24;background:#f5f6f8;}}</style>
</head><body>{body}<script>setTimeout(()=>window.close(),3000);</script></body></html>"""


# ---------- Debug: per-task dispatch logs ----------

@app.get("/api/tasks/{task_id}/logs")
def list_task_logs(task_id: int):
    """List every dispatch log file for a task (newest first), plus the
    contents of the most recent one. Logs include the full prompt → response
    transcript for openai_compat agents and stdout/stderr for CLI agents."""
    log_dir = Path(__file__).resolve().parent.parent / "logs"
    files = sorted(log_dir.glob(f"task-{task_id}-*.log"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    summary = []
    for f in files:
        st = f.stat()
        summary.append({
            "name": f.name,
            "size": st.st_size,
            "mtime": datetime.utcfromtimestamp(st.st_mtime).isoformat(),
        })
    latest = files[0].read_text(encoding="utf-8", errors="replace") if files else ""
    return {"files": summary, "latest_name": files[0].name if files else None, "latest": latest}


@app.get("/api/tasks/{task_id}/logs/{name}")
def get_task_log(task_id: int, name: str):
    """Return one specific log file's contents. Path-traversal-safe."""
    if "/" in name or ".." in name:
        raise HTTPException(400, "Invalid name")
    log_dir = Path(__file__).resolve().parent.parent / "logs"
    target = (log_dir / name).resolve()
    try:
        target.relative_to(log_dir.resolve())
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.is_file():
        raise HTTPException(404, "Log not found")
    if not name.startswith(f"task-{task_id}-"):
        raise HTTPException(400, "Log doesn't belong to this task")
    return {"name": name, "content": target.read_text(encoding="utf-8", errors="replace")}


# ---------- Sweep / archive ----------

@app.post("/api/sweep-done")
def sweep_done(s: Session = Depends(db_session)):
    """Move all 'done' tasks into 'archived'. Returns the affected ids so the
    UI can animate them out."""
    rows = s.execute(select(Task).where(Task.status == "done")).scalars().all()
    ids = [t.id for t in rows]
    for t in rows:
        t.status = "archived"
    return {"archived_ids": ids}


# ---------- Wiki / memory ----------

@app.get("/api/wiki/index")
def wiki_index_endpoint(s: Session = Depends(db_session)):
    """Hierarchical index of completed tasks with wiki pages."""
    from .wiki import _safe_category
    rows = s.execute(
        select(Task).where(Task.wiki_path.is_not(None))
        .order_by(Task.completed_at.desc().nullslast())
    ).scalars().all()
    buckets: dict[str, list[dict]] = {}
    for t in rows:
        cat = _safe_category(t.category)
        buckets.setdefault(cat, []).append({
            "id": t.id,
            "title": t.title,
            "path": t.wiki_path,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
            "cost_usd": t.cost_usd,
            "assignee": t.assignee,
        })
    return {"buckets": buckets}


@app.get("/api/wiki/page")
def wiki_page_endpoint(path: str):
    """Read a wiki markdown page by relative path. Refuses to traverse outside
    the wiki directory."""
    from .wiki import WIKI_DIR
    base = WIKI_DIR.resolve()
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.is_file():
        raise HTTPException(404, "Wiki page not found")
    return {"path": path, "markdown": target.read_text(encoding="utf-8")}


# ---------- App settings ----------

class TickIn(BaseModel):
    tick_minutes: int


@app.get("/api/settings")
def get_settings(s: Session = Depends(db_session)):
    from .db import AppSetting
    rows = s.execute(select(AppSetting)).scalars().all()
    settings = {r.key: r.value for r in rows}
    return {
        "tick_minutes": int(settings.get("tick_minutes") or config.tick_minutes()),
    }


@app.post("/api/settings/tick")
def set_tick(payload: TickIn, s: Session = Depends(db_session)):
    from .db import AppSetting
    if payload.tick_minutes < 1 or payload.tick_minutes > 10080:
        raise HTTPException(400, "tick_minutes must be between 1 and 10080")
    row = s.get(AppSetting, "tick_minutes")
    if row:
        row.value = str(payload.tick_minutes)
    else:
        s.add(AppSetting(key="tick_minutes", value=str(payload.tick_minutes)))
    s.flush()
    s.commit()
    # Live-reschedule the tick job.
    from .scheduler import reschedule_tick
    reschedule_tick(payload.tick_minutes)
    return {"tick_minutes": payload.tick_minutes}


# ---------- Frontend ----------

@app.get("/")
def root():
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
