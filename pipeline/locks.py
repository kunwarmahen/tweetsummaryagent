"""The shared run lock: collect, process, deliver, run, resume and replay never overlap.

Bounded waits let a colliding *different* phase run back-to-back instead of being silently
dropped. Same-type jobs never overlap (APScheduler runs each with max_instances=1), so any
contention is collect-vs-process-vs-deliver. On timeout we skip and let the next fire self-heal.
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger("pipeline")

_run_lock = threading.Lock()

DELIVER_LOCK_WAIT_SECONDS = 30 * 60   # the once-daily send must not be dropped (critical)
PROCESS_LOCK_WAIT_SECONDS = 25 * 60   # draft refresh waits out a ~20-min collect, then rebuilds fresh
COLLECT_LOCK_WAIT_SECONDS = 10 * 60   # collect waits out a short process/deliver before scraping


def is_running() -> bool:
    return _run_lock.locked()


def acquire(job: str, wait_seconds: float, *, critical: bool = False) -> bool:
    """Acquire the shared run lock, waiting up to `wait_seconds` (<=0 = don't wait, just skip)."""
    if wait_seconds <= 0:
        return _run_lock.acquire(blocking=False)
    if _run_lock.acquire(blocking=True, timeout=wait_seconds):
        return True
    log = logger.error if critical else logger.warning
    log("%s could not acquire the run lock within %.0f s; skipping this fire.", job, wait_seconds)
    return False


def release() -> None:
    _run_lock.release()
