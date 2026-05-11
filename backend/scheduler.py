"""APScheduler integration. The old polling tick is gone — task dispatch is
now handled by the per-agent worker pool in `workers.py`. APScheduler is
retained only for user-defined cron jobs: each enabled CronJob registers a
trigger that, on fire, creates a Task with status=todo. The worker pool then
claims it on its next poll.
"""

import logging
import re
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import config
from .db import CronJob, Task, get_session

log = logging.getLogger("agent-kanban.scheduler")

_scheduler: BackgroundScheduler | None = None

CRON_JOB_PREFIX = "cron-"

_INTERVAL_RE = re.compile(r"^\s*(\d+)\s*([mhd])\s*$")


def parse_interval(value: str) -> dict:
    m = _INTERVAL_RE.match(value or "")
    if not m:
        raise ValueError(f"Invalid interval '{value}'. Use e.g. 30m, 2h, 1d.")
    n, unit = int(m.group(1)), m.group(2)
    if n <= 0:
        raise ValueError("Interval must be positive.")
    return {"minutes": n} if unit == "m" else {"hours": n} if unit == "h" else {"days": n}


def build_trigger(kind: str, value: str, start_date: datetime | None = None):
    """All triggers run in UTC to match the scheduler. APScheduler defaults
    triggers to the OS local timezone otherwise, which produces nonsensical
    next_run_time values once you cross a tz boundary.

    `start_date` (UTC, naive or tz-aware) anchors the schedule. For interval
    triggers this is critical across server restarts: without it APScheduler
    starts counting from "now" at trigger creation, so a 30m cron pushed by
    one full interval on every restart. Pass last_fired_at (or created_at)
    to ride the original cadence."""
    from datetime import timezone as _tz
    if start_date is not None and start_date.tzinfo is None:
        start_date = start_date.replace(tzinfo=_tz.utc)
    if kind == "interval":
        kwargs = parse_interval(value)
        if start_date is not None:
            kwargs["start_date"] = start_date
        return IntervalTrigger(**kwargs, timezone=_tz.utc)
    if kind == "cron":
        return CronTrigger.from_crontab(value, timezone=_tz.utc)
    raise ValueError(f"Unknown schedule kind: {kind}")


def validate_schedule(kind: str, value: str) -> None:
    """Raise ValueError if the schedule is invalid. Used by API layer."""
    build_trigger(kind, value)


def _fire_cron(cron_id: int) -> None:
    """Materialize a fresh Task from the CronJob template. Always created as
    `todo` — the worker pool claims it on its next poll."""
    s = get_session()
    try:
        cj = s.get(CronJob, cron_id)
        if not cj or not cj.enabled:
            log.info("Cron %s not found or disabled; skipping fire", cron_id)
            return
        assignee = cj.assignee
        if not config.agent_exists(assignee):
            log.warning("Cron %s assignee '%s' no longer exists; skipping",
                        cron_id, assignee)
            return
        t = Task(
            title=cj.title,
            description=cj.description,
            assignee=assignee,
            created_by=f"cron:{cj.id}",
            status="todo",
            native_tools_json=cj.native_tools_json or "[]",
            category=cj.category or "",
            model=cj.model or "",
        )
        if cj.mcp_servers:
            t.mcp_servers = list(cj.mcp_servers)
        s.add(t)
        cj.last_fired_at = datetime.utcnow()
        s.commit()
        log.info("Cron %s fired -> task %s (assignee=%s)", cron_id, t.id, assignee)
    finally:
        s.close()
    # Nudge workers so they don't wait the poll interval for a fresh cron task.
    try:
        from .workers import wake_all
        wake_all()
    except Exception:
        pass


def _job_id(cron_id: int) -> str:
    return f"{CRON_JOB_PREFIX}{cron_id}"


def register_cron_job(cron: CronJob) -> None:
    """Add or replace the APScheduler job for this CronJob row."""
    if _scheduler is None:
        return
    if not cron.enabled:
        unregister_cron_job(cron.id)
        return
    # Anchor the schedule on last_fired_at (or created_at) so the next fire
    # falls on the original cadence rather than restart_time + interval.
    anchor = cron.last_fired_at or cron.created_at
    trigger = build_trigger(cron.schedule_kind, cron.schedule_value, anchor)
    _scheduler.add_job(
        _fire_cron,
        trigger=trigger,
        args=[cron.id],
        id=_job_id(cron.id),
        replace_existing=True,
        # If the host was asleep / GIL was contended, fire when we wake up
        # instead of silently dropping the run. coalesce=True makes a 3-hour
        # gap fire once, not three times in a row.
        coalesce=True,
        max_instances=1,
        misfire_grace_time=None,
    )
    log.info("Registered cron %s (%s %s)", cron.id, cron.schedule_kind, cron.schedule_value)


def unregister_cron_job(cron_id: int) -> None:
    if _scheduler is None:
        return
    try:
        _scheduler.remove_job(_job_id(cron_id))
        log.info("Unregistered cron %s", cron_id)
    except Exception:
        pass


def next_run_time(cron_id: int) -> datetime | None:
    """Return the cron's next scheduled fire time as a naive UTC datetime,
    or None if not scheduled."""
    from datetime import timezone as _tz
    if _scheduler is None:
        return None
    try:
        job = _scheduler.get_job(_job_id(cron_id))
    except Exception:
        return None
    if not job or not job.next_run_time:
        return None
    dt = job.next_run_time
    # Force into UTC before stripping tzinfo so the wire value is always UTC.
    if dt.tzinfo is not None:
        dt = dt.astimezone(_tz.utc)
    return dt.replace(tzinfo=None)


def _load_existing_crons() -> None:
    s = get_session()
    try:
        for cj in s.query(CronJob).filter(CronJob.enabled == True).all():  # noqa: E712
            try:
                register_cron_job(cj)
            except Exception as e:
                log.error("Could not register cron %s: %s", cj.id, e)
    finally:
        s.close()


def reschedule_tick(minutes: int) -> None:
    """No-op for backwards compatibility. The polling tick is gone — workers
    handle dispatch continuously now."""
    return None


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.start()
    log.info("Scheduler started (cron jobs only; tick removed)")
    _load_existing_crons()


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def run_tick_now() -> list[int]:
    """Manual nudge: wake workers so any queued tasks are picked up immediately."""
    try:
        from .workers import wake_all
        wake_all()
    except Exception:
        pass
    return []


def run_cron_now(cron_id: int) -> None:
    """Fire a single cron job immediately (manual button / debugging)."""
    _fire_cron(cron_id)
