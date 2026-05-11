"""Wiki: render completed tasks as standalone markdown pages with cross-links.

Layout
------
    wiki/
      index.md                  ← regenerated on every completion
      <category-path>/
        <slug>-<id>.md          ← one file per completed task

Each task page has:
  - YAML front-matter (task id, title, category, assignee, cost, etc.)
  - The original prompt
  - The agent's report (and any other notes)
  - A "Subtasks" section (auto-linked) if any child tasks have wiki pages
  - A back-link to the parent task's page (if any)

Hyperlinks are written as relative paths so the wiki is self-contained and
opens correctly in any markdown viewer (Obsidian, GitHub, VS Code).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Task, get_session

WIKI_DIR = Path(__file__).resolve().parent.parent / "wiki"
INBOX_DIR_NAME = "inbox"
INDEX_FILENAME = "index.md"

log = logging.getLogger("agent-kanban.wiki")


# ---------- Path helpers ----------

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(s: str) -> str:
    s = (s or "").lower().strip()
    s = _SLUG_RE.sub("-", s).strip("-")
    return s[:80] or "untitled"


def _safe_category(category: str | None) -> str:
    """Sanitize a slash-separated category path. Each segment slugified.
    Empty/None becomes the inbox."""
    if not category or not category.strip():
        return INBOX_DIR_NAME
    parts = [slugify(p) for p in category.split("/") if p.strip()]
    return "/".join(parts) if parts else INBOX_DIR_NAME


def relative_path_for(task: Task, parent: Task | None = None) -> str:
    """Return the path the page would have, relative to WIKI_DIR. Stable
    across title edits because we anchor with the task id.

    Layout:
      - Regular task:  <category>/<slug>-<id>.md
      - Epic:          <category>/<slug>-<id>/_epic.md  (folder)
      - Sub of epic:   <epic-category>/<epic-slug>-<epic-id>/<slug>-<id>.md
    """
    if (task.kind or "task") == "epic":
        cat = _safe_category(task.category)
        return f"{cat}/{slugify(task.title)}-{task.id}/_epic.md"
    if parent and (parent.kind or "task") == "epic":
        epic_cat = _safe_category(parent.category)
        epic_dir = f"{slugify(parent.title)}-{parent.id}"
        return f"{epic_cat}/{epic_dir}/{slugify(task.title)}-{task.id}.md"
    cat = _safe_category(task.category)
    return f"{cat}/{slugify(task.title)}-{task.id}.md"


def _absolute_path(rel: str) -> Path:
    return WIKI_DIR / rel


def _rel_link(from_rel: str, to_rel: str) -> str:
    """Compute a relative markdown link path. Both inputs are relative to WIKI_DIR."""
    from_dir = (WIKI_DIR / from_rel).parent
    to_abs = WIKI_DIR / to_rel
    try:
        return str(to_abs.relative_to(from_dir, walk_up=True))  # py 3.12+
    except (TypeError, ValueError):
        # Fallback for older Pythons or paths that don't share a root.
        import os as _os
        return _os.path.relpath(to_abs, from_dir)


# ---------- Rendering ----------

def _front_matter(task: Task) -> str:
    fields = {
        "task_id": task.id,
        "title": task.title,
        "category": task.category or INBOX_DIR_NAME,
        "assignee": task.assignee,
        "status": task.status,
        "created": task.created_at.isoformat() if task.created_at else None,
        "started": task.started_at.isoformat() if task.started_at else None,
        "completed": task.completed_at.isoformat() if task.completed_at else None,
        "cost_usd": task.cost_usd,
        "parent_task_id": task.parent_task_id,
    }
    lines = ["---"]
    for k, v in fields.items():
        if v is None:
            continue
        if isinstance(v, str) and (":" in v or "\n" in v):
            v = json.dumps(v)
        lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines)


def _format_dt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else "—"


def _render_page(task: Task, parent: Task | None, children: list[Task]) -> str:
    rel = relative_path_for(task, parent)

    head = [
        _front_matter(task),
        "",
        f"# {task.title}",
        "",
    ]

    bits = [f"**Assignee:** `{task.assignee}`"]
    if task.cost_usd is not None:
        bits.append(f"**Cost:** ${task.cost_usd:.6f}".rstrip("0").rstrip("."))
    bits.append(f"**Completed:** {_format_dt(task.completed_at)}")
    head.append("> " + " · ".join(bits))
    head.append("")

    if parent and parent.wiki_path:
        link = _rel_link(rel, parent.wiki_path)
        head.append(f"[← Parent: {parent.title}]({link})")
        head.append("")

    body = []

    if task.description and task.description.strip():
        body.append("## Prompt")
        body.append("")
        body.append(task.description.strip())
        body.append("")

    # The agent's notes — typically the final report, plus any system notes.
    if task.notes:
        body.append("## Notes & activity")
        body.append("")
        for n in task.notes:
            stamp = _format_dt(n.created_at)
            body.append(f"**`{n.author}` · {stamp}**")
            body.append("")
            body.append((n.body or "").strip())
            body.append("")

    if children:
        body.append("## Subtasks")
        body.append("")
        for c in sorted(children, key=lambda x: (x.completed_at or x.created_at or datetime.min)):
            if c.wiki_path:
                link = _rel_link(rel, c.wiki_path)
                body.append(f"- [{c.title}]({link})")
            else:
                body.append(f"- {c.title} *(no wiki page yet)*")
        body.append("")

    if task.usage_json:
        try:
            usage = json.loads(task.usage_json)
        except json.JSONDecodeError:
            usage = None
        if usage:
            body.append("## Usage")
            body.append("")
            for k in ("prompt_tokens", "completion_tokens", "total_tokens",
                      "input_tokens", "output_tokens"):
                if isinstance(usage.get(k), int):
                    body.append(f"- **{k}**: {usage[k]:,}")
            body.append("")

    # Footer link to index — also a relative path.
    body.append("---")
    body.append("")
    body.append(f"[Index]({_rel_link(rel, INDEX_FILENAME)})")
    body.append("")

    return "\n".join(head + body)


def _render_index(tasks: list[Task]) -> str:
    """Group completed tasks by category and emit a hierarchical index."""
    buckets: dict[str, list[Task]] = {}
    for t in tasks:
        cat = _safe_category(t.category)
        buckets.setdefault(cat, []).append(t)

    out = ["# Wiki Index", "",
           f"_{len(tasks)} task{'s' if len(tasks) != 1 else ''} indexed._", ""]

    for cat in sorted(buckets):
        out.append(f"## {cat}")
        out.append("")
        rows = sorted(
            buckets[cat],
            key=lambda x: (x.completed_at or x.created_at or datetime.min),
            reverse=True,
        )
        for t in rows:
            stamp = _format_dt(t.completed_at)
            cost = f" · ${t.cost_usd:.4f}".rstrip("0").rstrip(".") if t.cost_usd else ""
            out.append(f"- [{t.title}]({t.wiki_path}) — `{t.assignee}` · {stamp}{cost}")
        out.append("")

    return "\n".join(out)


# ---------- Public API ----------

def write_task_page(task_id: int) -> str | None:
    """Write the wiki page for the given completed task. Also regenerates the
    parent's page (so it picks up the new subtask link) and the global index.

    Returns the relative wiki path, or None on error."""
    s = get_session()
    try:
        task = s.get(Task, task_id)
        if not task:
            return None
        # Look up parent and children in the same session.
        parent = (s.get(Task, task.parent_task_id) if task.parent_task_id else None)
        rel = relative_path_for(task, parent)
        children = list(s.execute(
            select(Task).where(Task.parent_task_id == task.id)
        ).scalars().all())

        path = _absolute_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_render_page(task, parent, children), encoding="utf-8")
        task.wiki_path = rel
        s.commit()

        # Re-render the parent so it lists this new subtask.
        if parent and parent.wiki_path:
            try:
                parent_children = list(s.execute(
                    select(Task).where(Task.parent_task_id == parent.id)
                ).scalars().all())
                grandparent = (s.get(Task, parent.parent_task_id)
                               if parent.parent_task_id else None)
                _absolute_path(parent.wiki_path).write_text(
                    _render_page(parent, grandparent, parent_children),
                    encoding="utf-8",
                )
            except Exception as e:
                log.warning("Could not rewrite parent wiki page: %s", e)

        regenerate_index(s)
        return rel
    finally:
        s.close()


def regenerate_index(s: Session | None = None) -> None:
    own = False
    if s is None:
        s = get_session()
        own = True
    try:
        rows = s.execute(
            select(Task).where(Task.wiki_path.is_not(None))
        ).scalars().all()
        WIKI_DIR.mkdir(parents=True, exist_ok=True)
        (WIKI_DIR / INDEX_FILENAME).write_text(
            _render_index(list(rows)), encoding="utf-8",
        )
    finally:
        if own:
            s.close()


def remove_task_page(task_id: int) -> None:
    """Delete the wiki page for a task and regenerate the index."""
    s = get_session()
    try:
        task = s.get(Task, task_id)
        if task and task.wiki_path:
            try:
                _absolute_path(task.wiki_path).unlink(missing_ok=True)
            except Exception as e:
                log.warning("Could not delete wiki page %s: %s", task.wiki_path, e)
            task.wiki_path = None
            s.commit()
        regenerate_index(s)
    finally:
        s.close()
