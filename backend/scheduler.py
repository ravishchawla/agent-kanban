"""APScheduler tick: every N minutes, claim all pending todo tasks
(setting them to in_progress) and dispatch each in a worker thread.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from . import config
from .agents import claim_pending_tasks, dispatch_task

log = logging.getLogger("agent-kanban.scheduler")

_scheduler: BackgroundScheduler | None = None
_executor: ThreadPoolExecutor | None = None


def _tick() -> list[int]:
    claimed = claim_pending_tasks()
    if not claimed:
        log.info("Tick: no pending tasks")
        return claimed
    log.info("Tick: dispatching %d task(s): %s", len(claimed), claimed)
    assert _executor is not None
    for tid in claimed:
        _executor.submit(dispatch_task, tid)
    return claimed


def start_scheduler() -> None:
    global _scheduler, _executor
    if _scheduler is not None:
        return
    _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agent-runner")
    _scheduler = BackgroundScheduler(timezone="UTC")
    minutes = config.tick_minutes()
    _scheduler.add_job(_tick, IntervalTrigger(minutes=minutes),
                       id="agent-tick", replace_existing=True,
                       next_run_time=None)  # do not auto-fire on boot
    _scheduler.start()
    log.info("Scheduler started; tick every %d minute(s)", minutes)


def stop_scheduler() -> None:
    global _scheduler, _executor
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    if _executor:
        _executor.shutdown(wait=False, cancel_futures=False)
        _executor = None


def run_tick_now() -> list[int]:
    """Fire a tick immediately (manual button / debugging)."""
    return _tick()
