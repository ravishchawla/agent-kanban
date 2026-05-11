"""Per-agent worker pool.

Each dispatchable agent (anything with `type` in {cli, openai_compat, webhook})
gets N worker threads, where N comes from `workers:` in agents.yml (default 1).
Each worker runs a continuous claim-and-dispatch loop:

    while not stopping:
        task_id = claim_one_for(agent_name)   # atomic todo→in_progress
        if task_id is not None:
            dispatch_task(task_id)            # full pipeline (existing)
        else:
            sleep(POLL_INTERVAL_SECONDS)

A per-agent lock around the claim avoids races between siblings on the same
queue. dispatch_task itself can take many minutes (LLM calls, subprocesses)
which is fine — that worker is busy until done; siblings keep claiming.

The old IntervalTrigger tick is gone. Crons still fire on schedule (APScheduler),
but they create tasks as `todo` and let the worker pool pick them up.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from . import config
from .agents import dispatch_task
from .db import Task, get_session

log = logging.getLogger("agent-kanban.workers")

POLL_INTERVAL_SECONDS = 1.5
WAKE_BUDGET_FAST = 0.05  # cap busy-loop avoidance after a manual wake


@dataclass
class WorkerState:
    name: str
    agent_name: str
    status: str = "idle"   # "idle" | "busy" | "stopped"
    current_task_id: Optional[int] = None
    last_pickup_at: Optional[datetime] = None
    last_finish_at: Optional[datetime] = None
    thread: Optional[threading.Thread] = field(default=None, repr=False)


_workers: list[WorkerState] = []
_agent_locks: dict[str, threading.Lock] = {}
_stop_event = threading.Event()
_wake_event = threading.Event()


def _claim_one_for_agent(agent_name: str) -> int | None:
    """Atomically claim the oldest todo task for this agent. Returns id or None."""
    lock = _agent_locks.setdefault(agent_name, threading.Lock())
    with lock:
        s = get_session()
        try:
            t = s.execute(
                select(Task).where(
                    Task.assignee == agent_name,
                    Task.status == "todo",
                ).order_by(Task.created_at).limit(1)
            ).scalar_one_or_none()
            if not t:
                return None
            t.status = "in_progress"
            t.started_at = datetime.utcnow()
            tid = t.id
            s.commit()
            return tid
        finally:
            s.close()


def _worker_loop(state: WorkerState) -> None:
    log.info("Worker %s (agent=%s) started", state.name, state.agent_name)
    while not _stop_event.is_set():
        try:
            task_id = _claim_one_for_agent(state.agent_name)
        except Exception as e:
            log.exception("Worker %s claim failed: %s", state.name, e)
            task_id = None
        if task_id is not None:
            state.status = "busy"
            state.current_task_id = task_id
            state.last_pickup_at = datetime.utcnow()
            try:
                dispatch_task(task_id)
            except Exception:
                log.exception("Worker %s dispatch crashed for task %s",
                              state.name, task_id)
            state.last_finish_at = datetime.utcnow()
            state.current_task_id = None
            state.status = "idle"
            # Loop again immediately — there may be another task in the queue.
            continue
        # Idle wait: short sleep, interrupted by wake_event.
        _wake_event.wait(timeout=POLL_INTERVAL_SECONDS)
        _wake_event.clear()
    state.status = "stopped"
    log.info("Worker %s stopped", state.name)


def start_workers() -> None:
    """Spawn worker threads for every dispatchable agent in agents.yml."""
    global _workers, _stop_event, _wake_event
    _stop_event = threading.Event()
    _wake_event = threading.Event()
    _workers = []
    for name, cfg in config.agent_registry().items():
        atype = cfg.get("type")
        if atype not in ("cli", "openai_compat", "webhook"):
            continue
        n = max(1, int(cfg.get("workers", 1)))
        for i in range(n):
            worker_name = f"{name}-{i + 1}" if n > 1 else name
            state = WorkerState(name=worker_name, agent_name=name)
            t = threading.Thread(
                target=_worker_loop, args=(state,),
                daemon=True, name=f"worker-{worker_name}",
            )
            state.thread = t
            _workers.append(state)
            t.start()
    log.info("Started %d worker(s) across %d agent(s)",
             len(_workers), len({w.agent_name for w in _workers}))


def stop_workers() -> None:
    _stop_event.set()
    _wake_event.set()
    # Threads are daemons so we don't strictly need to join, but give them a moment.
    for w in _workers:
        if w.thread:
            w.thread.join(timeout=2)


def wake_all() -> None:
    """Nudge idle workers to claim immediately instead of waiting out the poll."""
    _wake_event.set()


def workers_snapshot() -> list[dict]:
    """Snapshot of every worker for the UI."""
    out = []
    for w in _workers:
        out.append({
            "name": w.name,
            "agent": w.agent_name,
            "status": w.status,
            "current_task_id": w.current_task_id,
            "last_pickup_at": w.last_pickup_at.isoformat() if w.last_pickup_at else None,
            "last_finish_at": w.last_finish_at.isoformat() if w.last_finish_at else None,
        })
    return out
