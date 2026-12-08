"""Pipeline orchestrator — runs the agents over a shared DigestRun state.

Collector -> Filter -> Summarizer -> Reporter, snapshotting state after each stage and
recording the run (status, counts, digest path) in the database.

    locks    the shared run lock every entry point serializes on
    records  digest-run / job-run / draft rows, per-run settings, the delivery window
    archive  raw archive, digested-tweet dedup, analytics refresh, backfills
    phases   run / collect / refresh_draft / deliver / resume / replay
    admin    delete_run / reset_runs

This module holds the lock-guarded entry points the scheduler and web UI call, and re-exports
the public functions so callers keep using `pipeline.<name>`.

NOTE: the Collector uses Playwright's sync API, so callers inside an asyncio event loop
(FastAPI) must invoke this in a worker thread.
"""
from __future__ import annotations

import logging

from config import settings  # noqa: F401  (re-exported: tests/routes patch pipeline.settings)
from state import DigestRun

from . import locks
from .admin import delete_run, reset_runs
from .archive import backfill_job_runs, backfill_raw_archive
from .locks import is_running
from .phases import collect, deliver, is_replayable, refresh_draft, replay, resume, run

__all__ = [
    "collect", "collect_guarded", "delete_run", "deliver", "deliver_guarded",
    "backfill_job_runs", "backfill_raw_archive", "is_replayable", "is_running",
    "refresh_draft", "refresh_draft_guarded", "replay", "replay_guarded", "reset_runs",
    "resume", "resume_guarded", "run", "run_guarded",
]

logger = logging.getLogger("pipeline")


def _no_wait(job: str, fn, *args, **kwargs):
    """Manual actions: skip (don't queue) if anything else holds the lock."""
    if not locks.acquire(job, 0):
        logger.info("A run is already in progress; skipping %s.", job)
        return None
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None  # already recorded on the DigestRun row
    finally:
        locks.release()


def run_guarded(max_accounts: int | None = None) -> DigestRun | None:
    """Run the pipeline unless one is already in progress."""
    return _no_wait("run", run, max_accounts=max_accounts)


def resume_guarded(run_id: int | None = None) -> DigestRun | None:
    """Resume a failed run unless one is already in progress."""
    return _no_wait("resume", resume, run_id=run_id)


def replay_guarded(source_run_id: int, overrides: dict | None = None,
                   deliver: bool = False) -> DigestRun | None:
    """Replay a past run (no re-scrape) unless one is already in progress."""
    return _no_wait("replay", replay, source_run_id, overrides=overrides, deliver=deliver)


def collect_guarded(trigger: str = "schedule", deep: bool = False) -> int:
    """Scrape new tweets into the archive (Phase 1).

    Waits a bounded time for a colliding process/deliver to finish (rather than dropping the
    scrape for a whole interval); on timeout it skips, and the next collect early-stops to catch
    up. Returns the number of newly-archived tweets (0 if skipped or nothing new).
    """
    if not locks.acquire("Collection", locks.COLLECT_LOCK_WAIT_SECONDS):
        return 0
    try:
        return collect(trigger=trigger, deep=deep)
    except Exception:
        logger.exception("Collection failed")
        return 0
    finally:
        locks.release()
        _check_collection_health()


def _check_collection_health() -> None:
    """Alert if collection has quietly stopped working (expired cookies, throttling)."""
    try:
        from agents import health
        health.check_collection()
    except Exception:
        logger.exception("Collection health check failed")


def refresh_draft_guarded(trigger: str = "schedule") -> DigestRun | None:
    """Refresh the live draft digest (Phase 2).

    Waits a bounded time for a colliding collect to finish so the draft is rebuilt *with* the
    fresh scrape (instead of being skipped and going stale until the next process tick); on
    timeout it skips, and the next refresh self-heals (the draft is rebuilt from the archive).
    """
    if not locks.acquire("Draft refresh", locks.PROCESS_LOCK_WAIT_SECONDS):
        return None
    try:
        return refresh_draft(trigger=trigger)
    except Exception:
        logger.exception("Draft refresh failed")
        return None
    finally:
        locks.release()


def deliver_guarded() -> DigestRun | None:
    """Finalize + send the day's digest (Phase 3).

    Delivery is the once-daily critical job and must not be dropped just because a collect/process
    job is mid-run when its cron fires, so it waits the longest for the shared lock (a collect
    scrape holds it ~20 min). Bounded so a wedged run can't hang the scheduler thread forever; the
    missed-delivery alarm is louder than a brief stall.
    """
    if not locks.acquire("Delivery", locks.DELIVER_LOCK_WAIT_SECONDS, critical=True):
        return None
    try:
        return deliver()
    except Exception:
        return None  # already recorded on the DigestRun row
    finally:
        locks.release()
