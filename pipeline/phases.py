"""The pipeline itself: Collector -> Filter -> Thread -> Cluster -> Summarize -> Report.

Decoupled phases: Collect (every N hrs) -> Process/draft (every M hrs) -> Deliver (evening).
Collection scrapes into the raw archive; processing rebuilds a live draft digest from the archive
without delivering; delivery finalizes the draft, sends it, and commits cross-day dedup.
`run()` is the original all-in-one path; `resume()` and `replay()` re-enter from snapshots.

Callers should normally go through the lock-guarded wrappers in `pipeline/__init__.py`.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from agents.base import AgentContext
from agents.clusterer import EmbeddingClusterer
from agents.collector import Collector
from agents.filter import Filter
from agents.reporter import Reporter
from agents.summarizer import Summarizer
from agents.threader import ThreadStitcher
from config import settings
from db.models import ClusteringMethod, DigestStyle, RunStatus
from state import DigestRun, load_latest_snapshot

from . import archive, records

logger = logging.getLogger("pipeline")


def _context(app_settings) -> AgentContext:
    return AgentContext(config=settings, app_settings=app_settings, logger=logger)


def stage_plan(ctx: AgentContext) -> list[tuple[str, "callable", "callable"]]:
    """Post-collection stages in order: (snapshot_label, should_run, agent_factory).

    Shared by every entry point so all execute the exact same sequence.
    """
    aps = ctx.app_settings
    return [
        ("2_filtered",   lambda: True,                 lambda: Filter(ctx)),
        ("2a_threaded",  lambda: aps.stitch_threads,   lambda: ThreadStitcher(ctx)),
        ("2b_clustered",
         lambda: aps.digest_style == DigestStyle.themed and aps.clustering_method == ClusteringMethod.embedding,
         lambda: EmbeddingClusterer(ctx)),
        ("3_summarized", lambda: True,                 lambda: Summarizer(ctx)),
        ("4_reported",   lambda: True,                 lambda: Reporter(ctx)),
    ]


def run_stages(ctx: AgentContext, state: DigestRun, start_after: str | None) -> None:
    """Run the post-collection stages, skipping everything up to and including `start_after`."""
    plan = stage_plan(ctx)
    labels = [label for label, _, _ in plan]
    start_idx = labels.index(start_after) + 1 if start_after in labels else 0
    for label, should_run, factory in plan[start_idx:]:
        if should_run():
            factory().run(state)
            state.snapshot(settings.data_dir, label)


def _fail(run_id: int, state: DigestRun, e: Exception, what: str) -> None:
    state.error = str(e)
    records.finish_run_row(run_id, state, RunStatus.failed, str(e))
    logger.exception("%s %s failed", what, run_id)


# ---------------------------------------------------------------- all-in-one
def run(max_accounts: int | None = None) -> DigestRun:
    app_settings = records.load_app_settings()
    ctx = _context(app_settings)

    run_id = records.create_run_row()
    records.record_params(run_id, app_settings, source_run_id=None)
    state = DigestRun(run_id=run_id)
    logger.info("=== Digest run %s started at %s ===", run_id, datetime.now(timezone.utc).isoformat())

    try:
        Collector(ctx, max_accounts=max_accounts).run(state)
        state.snapshot(settings.data_dir, "1_collected")
        archive.archive_raw(run_id, state)
        run_stages(ctx, state, start_after=None)

        archive.persist_tweets(run_id, state)
        archive.update_trends(run_id, state, app_settings)
        records.finish_run_row(run_id, state, RunStatus.success, None)
        logger.info("=== Digest run %s succeeded: %d tweets, %d themes -> %s ===",
                    run_id, len(state.filtered_tweets), len(state.themes), state.digest_path)
    except Exception as e:
        _fail(run_id, state, e, "Digest run")
        raise
    return state


# ---------------------------------------------------------------- phase 1: collect
def collect(trigger: str = "schedule", deep: bool = False) -> int:
    """Phase 1: scrape new tweets into the raw archive. No filter/summary/digest/delivery.

    The Collector skips tweets already archived (early-stop), so frequent collection stays cheap
    and avoids re-hammering X. Returns the number of newly-archived tweets. Records a JobRun row
    (even on error or zero-new) so the schedule's cadence is auditable.

    `deep=True` turns off the early stop at already-archived tweets and scans each account's whole
    time window instead — a one-off catch-up for tweets that sit *below* archived ones (e.g. after
    a scraping gap). Archiving is still deduped, so nothing is stored twice.
    """
    ctx = _context(records.load_app_settings())
    state = DigestRun()
    logger.info("=== Collection started at %s ===", datetime.now(timezone.utc).isoformat())
    job_id = records.start_job_run("collect", trigger)
    try:
        Collector(ctx, skip_known=not deep).run(state)
        added = archive.archive_raw(None, state)
        _instant_alerts(ctx, state)
        archive.refresh_daily_stats()
    except Exception as e:
        records.finish_job_run(job_id, len(state.raw_tweets), 0, "error", str(e))
        raise
    logger.info("=== Collection done: %d scraped, %d newly archived ===",
                len(state.raw_tweets), added)
    records.finish_job_run(job_id, len(state.raw_tweets), added, "ok", None)
    return added


def _instant_alerts(ctx: AgentContext, state: DigestRun) -> None:
    """Push any standout fresh VIP post right away. Never fails a collect."""
    try:
        from agents import instant
        n = instant.check(ctx, state.raw_tweets)
        if n:
            logger.info("Sent %d instant alert(s)", n)
    except Exception:
        logger.exception("Instant alert check failed")


# ---------------------------------------------------------------- phase 2: draft
def refresh_draft(trigger: str = "schedule") -> DigestRun | None:
    """Phase 2: rebuild the live draft digest from the archive (render only, never delivers).

    Reuses the single open draft row (or creates one) so the portal shows one growing "Today"
    digest. Does NOT persist tweets — that happens only at delivery, so each refresh shows the
    full set of tweets collected since the last delivery rather than disjoint slices. Logs a
    JobRun per call (incl. no-op/error) so the processing schedule's cadence is visible.
    """
    job_id = records.start_job_run("process", trigger)
    app_settings = records.load_app_settings({"deliver": False})
    # Cover everything since the last delivery (the Filter also reads this), not a fixed 24h slice.
    app_settings.time_window_hours = records.delivery_window_hours(app_settings.time_window_hours)
    raw = archive.load_archive_window(app_settings.time_window_hours)
    if not raw:
        logger.info("Draft refresh: no tweets in the archive window yet.")
        records.finish_job_run(job_id, 0, 0, "skipped", None)
        return None

    try:
        ctx = _context(app_settings)
        run_id = records.current_draft_id()
        if run_id is None:
            run_id = records.create_draft_row()
            records.record_params(run_id, app_settings, source_run_id=None)
        state = DigestRun(run_id=run_id)
        state.raw_tweets = raw
        logger.info("=== Draft refresh (run %s): %d archived tweets in window ===", run_id, len(raw))

        state.snapshot(settings.data_dir, "1_collected")
        run_stages(ctx, state, start_after=None)   # deliver=False → renders but doesn't send
        records.update_draft_row(run_id, state)
    except Exception as e:
        records.finish_job_run(job_id, len(raw), 0, "error", str(e))
        raise
    logger.info("=== Draft refresh (run %s) done: %d tweets, %d themes -> %s ===",
                run_id, len(state.filtered_tweets), len(state.themes), state.digest_path)
    records.finish_job_run(job_id, len(state.filtered_tweets), len(state.themes), "ok", None,
                           digest_path=state.digest_path)
    return state


# ---------------------------------------------------------------- phase 3: deliver
def deliver(min_window_hours: int | None = None) -> DigestRun | None:
    """Phase 3: finalize and send the day's digest, then commit cross-day dedup.

    Takes over the open draft row (or creates one), re-processes the archive window to be
    current, delivers via email/Telegram, persists the digested tweets (so they won't repeat
    tomorrow), indexes theme continuity, and marks the run success.

    `min_window_hours` forces a wider look-back for a one-off catch-up (e.g. to recover tweets a
    past run dropped); normal runs leave it None and span from the last delivery.
    """
    app_settings = records.load_app_settings({"deliver": True})
    app_settings.time_window_hours = records.delivery_window_hours(app_settings.time_window_hours,
                                                                   min_window_hours)
    raw = archive.load_archive_window(app_settings.time_window_hours)
    if not raw:
        logger.info("Delivery: nothing in the archive window to send.")
        return None

    ctx = _context(app_settings)
    run_id = records.current_draft_id() or records.create_draft_row()
    records.record_params(run_id, app_settings, source_run_id=None)  # the effective window/params
    records.mark_running(run_id, reset_start=True)   # date the run by its delivery, not draft birth
    state = DigestRun(run_id=run_id)
    state.raw_tweets = raw
    logger.info("=== Delivering digest (run %s): %d archived tweets in window ===", run_id, len(raw))

    try:
        state.snapshot(settings.data_dir, "1_collected")
        run_stages(ctx, state, start_after=None)       # deliver=True → reporter sends
        archive.persist_tweets(run_id, state)          # commit dedup: today's set is now "seen"
        _record_picks(run_id, state)
        archive.update_trends(run_id, state, app_settings, index_themes=True)
        records.finish_run_row(run_id, state, RunStatus.success, None)
        logger.info("=== Delivered run %s: %d tweets, %d themes -> %s (emailed=%s, telegram=%s) ===",
                    run_id, len(state.filtered_tweets), len(state.themes), state.digest_path,
                    state.emailed, state.telegram_sent)
    except Exception as e:
        _fail(run_id, state, e, "Delivery run")
        raise
    return state


def _record_picks(run_id: int, state: DigestRun) -> None:
    """Remember what was delivered (story continuity, accounts report). Never fails a delivery."""
    try:
        from agents import picks
        picks.record_delivered(run_id, state)
    except Exception:
        logger.exception("Could not record delivered picks for run %s", run_id)


# ---------------------------------------------------------------- resume / replay
def resume(run_id: int | None = None) -> DigestRun | None:
    """Resume a failed run from its furthest saved snapshot — no re-scraping.

    Loads the most advanced snapshot on disk for the run and continues the pipeline from the
    next stage, reusing the existing DigestRun row. Returns None if there's nothing to resume.
    """
    if run_id is None:
        run_id = records.latest_failed_run_id()
        if run_id is None:
            logger.info("No failed run to resume.")
            return None

    loaded = load_latest_snapshot(settings.data_dir, run_id)
    if loaded is None:
        logger.warning("No snapshot found for run %s; cannot resume.", run_id)
        return None
    state, stage = loaded
    state.run_id = run_id

    app_settings = records.load_app_settings()
    ctx = _context(app_settings)
    records.mark_running(run_id)
    logger.info("=== Resuming run %s from '%s' (%d tweets recovered) ===",
                run_id, stage, len(state.filtered_tweets) or len(state.raw_tweets))

    try:
        archive.archive_raw(run_id, state)   # idempotent; covers a run that failed before archiving
        run_stages(ctx, state, start_after=stage)
        archive.persist_tweets(run_id, state)
        archive.update_trends(run_id, state, app_settings)
        records.finish_run_row(run_id, state, RunStatus.success, None)
        logger.info("=== Resumed run %s succeeded: %d tweets, %d themes -> %s ===",
                    run_id, len(state.filtered_tweets), len(state.themes), state.digest_path)
    except Exception as e:
        _fail(run_id, state, e, "Resumed run")
        raise
    return state


def load_replay_state(source_run_id: int) -> DigestRun | None:
    """Load a source run's post-filter/threaded tweets for replay (pre-clustering).

    Returns a DigestRun whose `filtered_tweets` are ready to re-cluster + summarize + report,
    or None if no reusable snapshot exists. Threading is NOT re-run (we reuse the captured set).
    """
    run_dir = Path(settings.data_dir) / "runs" / str(source_run_id)
    for label in ("2a_threaded", "2_filtered"):
        snap = run_dir / f"{label}.json"
        if snap.is_file():
            return DigestRun.from_dict(json.loads(snap.read_text()))
    return None


def is_replayable(source_run_id: int) -> bool:
    return load_replay_state(source_run_id) is not None


def replay(source_run_id: int, overrides: dict | None = None, deliver: bool = False) -> DigestRun:
    """Re-run a past run's captured tweets through clustering+summarize+report — no re-scrape.

    Creates a NEW run linked to the source via source_run_id. `overrides` may set digest_style,
    clustering_method, ollama_model, similarity_threshold, and topics_override. Delivery
    (email/Telegram) is off unless `deliver` is True.
    """
    src = load_replay_state(source_run_id)
    if src is None:
        raise RuntimeError(
            f"Run {source_run_id} has no reusable snapshot to replay (it may be too old or "
            "its snapshots were deleted)."
        )

    overrides = dict(overrides or {})
    overrides["deliver"] = deliver
    app_settings = records.load_app_settings(overrides)
    ctx = _context(app_settings)

    run_id = records.create_run_row()
    records.record_params(run_id, app_settings, source_run_id=source_run_id)
    state = DigestRun(run_id=run_id)
    state.filtered_tweets = src.filtered_tweets
    logger.info("=== Replay run %s (from #%s): %d tweets, style=%s ===",
                run_id, source_run_id, len(state.filtered_tweets), app_settings.digest_style.value)

    try:
        # Start after threading: re-cluster (if applicable) + summarize + report only.
        run_stages(ctx, state, start_after="2a_threaded")
        # No persist_tweets: the source run already recorded these for cross-day dedup.
        records.finish_run_row(run_id, state, RunStatus.success, None)
        logger.info("=== Replay run %s succeeded: %d themes -> %s ===",
                    run_id, len(state.themes), state.digest_path)
    except Exception as e:
        _fail(run_id, state, e, "Replay run")
        raise
    return state
