from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .db import Task, Note, init_db, get_session
from .scheduler import start_scheduler, stop_scheduler, run_tick_now

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    start_scheduler()
    yield
    stop_scheduler()


app = FastAPI(title="Agent Kanban", lifespan=lifespan)


# ---------- Pydantic schemas ----------

class TaskCreateIn(BaseModel):
    title: str
    description: str = ""
    assignee: str = "human"
    created_by: str = "human"  # "human" or agent name
    parent_task_id: Optional[int] = None


class TaskUpdateIn(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    assignee: Optional[str] = None


class NoteIn(BaseModel):
    author: str = "human"
    body: str


def task_to_dict(t: Task) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "status": t.status,
        "assignee": t.assignee,
        "created_by": t.created_by,
        "parent_task_id": t.parent_task_id,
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
        name: {"type": a.get("type"), "tier": a.get("tier"),
               "description": a.get("description", "")}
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

    # Cost protection: agent-created tasks may only target free-tier assignees.
    if payload.created_by != "human":
        if not config.agent_exists(payload.created_by):
            raise HTTPException(400, f"Unknown creator agent: {payload.created_by}")
        if not config.is_free_tier(payload.assignee):
            raise HTTPException(
                403,
                f"Agent '{payload.created_by}' may only create tasks assigned to "
                f"free-tier agents. '{payload.assignee}' is not free-tier."
            )

    t = Task(
        title=payload.title,
        description=payload.description,
        assignee=payload.assignee,
        created_by=payload.created_by,
        parent_task_id=payload.parent_task_id,
    )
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
    if payload.status is not None:
        if payload.status not in ("todo", "in_progress", "done", "failed"):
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
    s.delete(t)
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


# ---------- Scheduler control ----------

@app.post("/api/tick")
def manual_tick():
    """Fire the scheduler tick immediately (useful for testing)."""
    started = run_tick_now()
    return {"dispatched_task_ids": started}


# ---------- Frontend ----------

@app.get("/")
def root():
    return FileResponse(FRONTEND_DIR / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
