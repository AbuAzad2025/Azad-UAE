"""In-process scheduler for the owner-panel automatic backups.

The schedule shown on ``/owner/scheduled-backups`` (enabled / frequency /
time / keep count) is stored by :class:`BackupService`, but the only trigger
was a Celery beat task. A deployment without a Celery worker therefore
displayed a schedule that never ran. This worker is the deployment-neutral
trigger: it wakes once a minute, decides whether a scheduled slot is due, and
runs the same ``BackupService.auto_backup_daily`` the Celery task runs.

Catch-up is intentional: if the machine was off at the scheduled time, the
backup runs at the next opportunity instead of being lost for the day.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import weakref
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 60
# A lock older than this cannot belong to a live run (a full system backup is
# minutes, not hours); it is treated as stale so one crash cannot disable the
# schedule forever.
_LOCK_STALE_SECONDS = 2 * 60 * 60

_FREQUENCIES = ("hourly", "daily", "weekly", "monthly")

_backup_schedulers: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _parse_time(value: str) -> tuple[int, int]:
    try:
        hour, minute = str(value or "02:00").strip().split(":")[:2]
        hour, minute = int(hour), int(minute)
    except (TypeError, ValueError):
        return 2, 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return 2, 0
    return hour, minute


def latest_slot(settings: dict, now: datetime) -> datetime | None:
    """Start of the most recent scheduled slot at or before ``now``."""
    frequency = str(settings.get("frequency") or "daily").lower()
    if frequency not in _FREQUENCIES:
        frequency = "daily"
    hour, minute = _parse_time(settings.get("backup_time"))
    if frequency == "hourly":
        return now.replace(minute=0, second=0, microsecond=0)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if frequency == "daily":
        return candidate - timedelta(days=1) if candidate > now else candidate
    if frequency == "weekly":
        candidate = candidate - timedelta(days=candidate.weekday())
        return candidate - timedelta(weeks=1) if candidate > now else candidate
    # monthly
    candidate = candidate.replace(day=1)
    if candidate > now:
        first_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        candidate = first_this_month - timedelta(days=1)
        candidate = candidate.replace(day=1, hour=hour, minute=minute)
    return candidate


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)


def is_backup_due(settings: dict, state: dict, now: datetime) -> bool:
    """True when a scheduled slot has passed with no run recorded after it."""
    if not settings.get("enabled", True):
        return False
    slot = latest_slot(settings, now)
    if slot is None:
        return False
    last_run = _parse_iso((state or {}).get("last_run_at"))
    return last_run is None or last_run < slot


def _acquire_lock(lock_path: str) -> bool:
    """Take the run lock; a stale or half-written lock is reclaimed.

    The lock is created with the built-in exclusive mode (``open(..., "x")``),
    never ``os.open`` + ``os.fdopen``: under eventlet on Windows the descriptor
    wrapper fails with "set_nonblocking() ... Windows pipes".
    """
    try:
        if os.path.exists(lock_path):
            age = time.time() - os.path.getmtime(lock_path)
            content = ""
            try:
                with open(lock_path, encoding="utf-8") as fh:
                    content = fh.read().strip()
            except OSError:
                pass
            if age > _LOCK_STALE_SECONDS or not content.isdigit():
                os.unlink(lock_path)
    except OSError:
        logger.debug("Backup scheduler lock inspection failed", exc_info=True)
    try:
        with open(lock_path, "x", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except FileExistsError:
        return False
    except OSError:
        logger.warning("Backup scheduler could not use its lock file", exc_info=True)
        return False
    return True


def run_due_backup(app) -> dict | None:
    """Run one scheduled backup when a slot is due; return its result."""
    from services.backup_service import BackupService

    with app.app_context():
        settings = BackupService.get_schedule_settings()
        state = BackupService.get_schedule_state()
        if not is_backup_due(settings, state, datetime.now().astimezone()):
            return None
        lock_path = os.path.join(BackupService.BACKUP_DIR, ".scheduler.lock")
        os.makedirs(BackupService.BACKUP_DIR, exist_ok=True)
        if not _acquire_lock(lock_path):
            return None
        try:
            logger.info("Scheduled backup started (frequency=%s)", settings.get("frequency"))
            return BackupService.auto_backup_daily()
        finally:
            with contextlib.suppress(OSError):
                os.unlink(lock_path)


def schedule_backup_scheduler(app, stop_event=None, *, skip_if_scheduled=False):
    """Start the backup worker thread; returns its handle."""
    existing = _backup_schedulers.get(app)
    if skip_if_scheduled and existing is not None:
        logger.info("Backup scheduler already started for this app - skipping duplicate")
        return existing
    if stop_event is None:
        stop_event = threading.Event()

    def backup_task():
        if not stop_event.is_set():
            time.sleep(CHECK_INTERVAL_SECONDS)
        while not stop_event.is_set():
            try:
                result = run_due_backup(app)
                if result:
                    logger.info("Scheduled backup completed: %s", result.get("filename") if isinstance(result, dict) else result)
            except Exception:
                logger.exception("Error in scheduled backup task")
            finally:
                stop_event.wait(CHECK_INTERVAL_SECONDS)

    thread = threading.Thread(target=backup_task, daemon=True, name="backup-scheduler")
    thread.start()
    handle = {"thread": thread, "stop_event": stop_event}
    _backup_schedulers[app] = handle
    logger.info("Backup scheduler started")
    return handle
