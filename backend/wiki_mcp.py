"""Built-in MCP server that exposes the agent kanban wiki + tasks.

Mounted into the FastAPI app at /mcp (Streamable HTTP transport). Auth via
`X-API-KEY: P1edPip3r` header — checked by middleware on the parent app.

Tools:
  - list_tasks(status, category, assignee, limit) — list tasks
  - get_task(task_id) — full task with notes
  - list_wiki_index() — categories & their wiki pages
  - search_wiki(query, limit) — case-insensitive substring search across pages
  - read_wiki_page(path) — full page markdown by relative path
"""

import json
import logging
from pathlib import Path
from sqlalchemy import select

from mcp.server.fastmcp import FastMCP

from .db import Task, get_session
from .wiki import WIKI_DIR, _safe_category, INDEX_FILENAME

log = logging.getLogger("agent-kanban.wiki-mcp")

mcp = FastMCP("kanban-wiki", stateless_http=True)
# Move the route to the sub-app's root so when mounted at "/mcp" it lives at "/mcp".
mcp.settings.streamable_http_path = "/"


def _task_brief(t: Task) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "status": t.status,
        "assignee": t.assignee,
        "category": t.category or "",
        "wiki_path": t.wiki_path,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
    }


def _task_full(t: Task) -> dict:
    return {
        **_task_brief(t),
        "description": t.description,
        "created_by": t.created_by,
        "parent_task_id": t.parent_task_id,
        "cost_usd": t.cost_usd,
        "notes": [
            {"author": n.author, "body": n.body,
             "created_at": n.created_at.isoformat()}
            for n in t.notes
        ],
    }


@mcp.tool()
def list_tasks(status: str = "",
               category: str = "",
               assignee: str = "",
               limit: int = 50) -> str:
    """List tasks on the kanban board.

    Args:
        status: Filter by status — todo | in_progress | done | failed | archived. Empty for any.
        category: Exact category match (e.g. "research/anthropic"). Empty for any.
        assignee: Filter by agent name (e.g. "claude-code"). Empty for any.
        limit: Max number of tasks to return (1-500). Default 50.
    """
    limit = max(1, min(int(limit), 500))
    with get_session() as s:
        q = s.query(Task)
        if status: q = q.filter(Task.status == status)
        if category: q = q.filter(Task.category == category)
        if assignee: q = q.filter(Task.assignee == assignee)
        rows = q.order_by(Task.created_at.desc()).limit(limit).all()
        return json.dumps([_task_brief(t) for t in rows], indent=2)


@mcp.tool()
def get_task(task_id: int) -> str:
    """Fetch a single task by id, including its description and full note history."""
    with get_session() as s:
        t = s.get(Task, task_id)
        if not t:
            return json.dumps({"error": f"Task {task_id} not found"})
        return json.dumps(_task_full(t), indent=2)


@mcp.tool()
def list_wiki_index() -> str:
    """Return the wiki index — every completed task with a wiki page, grouped by category."""
    with get_session() as s:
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
                "assignee": t.assignee,
                "cost_usd": t.cost_usd,
            })
    return json.dumps({"categories": buckets}, indent=2)


@mcp.tool()
def search_wiki(query: str, limit: int = 20) -> str:
    """Case-insensitive substring search across all wiki pages.

    Returns a list of matches with the relative path and a short snippet around
    the first hit in each page.

    Args:
        query: Substring to search for.
        limit: Max number of matches (1-100). Default 20.
    """
    limit = max(1, min(int(limit), 100))
    q = (query or "").lower().strip()
    if not q:
        return json.dumps({"matches": [], "error": "query is required"})
    matches: list[dict] = []
    if not WIKI_DIR.exists():
        return json.dumps({"matches": []})
    for path in sorted(WIKI_DIR.glob("**/*.md")):
        if path.name == INDEX_FILENAME:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as e:
            log.warning("Could not read %s: %s", path, e)
            continue
        idx = text.lower().find(q)
        if idx < 0:
            continue
        rel = str(path.relative_to(WIKI_DIR))
        snippet = text[max(0, idx - 80):idx + len(q) + 160]
        matches.append({
            "path": rel,
            "snippet": " ".join(snippet.split()),
        })
        if len(matches) >= limit:
            break
    return json.dumps({"matches": matches, "count": len(matches)}, indent=2)


@mcp.tool()
def read_wiki_page(path: str) -> str:
    """Read the full markdown content of a wiki page by relative path
    (e.g. 'research/anthropic/find-latest-news-on-anthropic-1.md')."""
    base = WIKI_DIR.resolve()
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return json.dumps({"error": "Invalid path"})
    if not target.is_file():
        return json.dumps({"error": "Not found"})
    return target.read_text(encoding="utf-8")


# The Starlette ASGI app exposing the MCP endpoint over Streamable HTTP.
mcp_asgi_app = mcp.streamable_http_app()
