"""Bookkeeping rows: digest runs (incl. the open draft), job runs, and per-run settings."""
from __future__ import annotations

import math
from datetime import datetime

from sqlmodel import select

from db.models import DigestRun as DigestRunRow, JobRun, RunStatus, Topic
from db.session import get_session, get_settings
from state import DigestRun
from timeutil import utcnow


# ---------------------------------------------------------------- settings
def to_namespace(aps, overrides: dict | None = None):
    """Copy a settings object into a plain namespace that can also hold per-run transient
    overrides (topics_override/deliver) the SQLModel itself would reject. Preserves enums."""
    from types import SimpleNamespace

    ns = SimpleNamespace(**{name: getattr(aps, name) for name in type(aps).model_fields})
    for key, value in (overrides or {}).items():
        setattr(ns, key, value)
    return ns


def load_app_settings(overrides: dict | None = None):
    with get_session() as session:
        return to_namespace(get_settings(session), overrides)


def effective_topics(app_settings) -> list[str]:
    """Topics this run will use: a per-run override if set, else the global Topic table."""
    override = getattr(app_settings, "topics_override", None)
    if override is not None:
        return override
    with get_session() as session:
        return [t.name for t in session.exec(select(Topic)).all()]


# ---------------------------------------------------------------- digest runs
def record_params(run_id: int, app_settings, source_run_id: int | None) -> None:
    """Snapshot the effective parameters onto the run row (so the UI shows 'what we did')."""
    with get_session() as session:
        row = session.get(DigestRunRow, run_id)
        if row is None:
            return
        row.source_run_id = source_run_id
        row.digest_style = app_settings.digest_style.value
        row.clustering_method = app_settings.clustering_method.value
        row.ollama_model = app_settings.ollama_model
        row.time_window_hours = app_settings.time_window_hours
        row.max_themes = app_settings.max_themes
        row.topics = ", ".join(effective_topics(app_settings)) or None
        session.add(row)
        session.commit()


def create_run_row(status: RunStatus = RunStatus.running) -> int:
    with get_session() as session:
        row = DigestRunRow(status=status)
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id


def create_draft_row() -> int:
    return create_run_row(RunStatus.draft)


def _set_counts(row: DigestRunRow, state: DigestRun) -> None:
    row.tweet_count = len(state.filtered_tweets)
    row.theme_count = len(state.themes)
    row.digest_path = state.digest_path
    handles = {t.handle for t in (state.raw_tweets or state.filtered_tweets)}
    if handles:
        row.account_count = len(handles)


def finish_run_row(run_id: int, state: DigestRun, status: RunStatus, error: str | None) -> None:
    with get_session() as session:
        row = session.get(DigestRunRow, run_id)
        row.status = status
        row.finished_at = utcnow()
        row.emailed = state.emailed
        row.telegram_sent = state.telegram_sent
        row.error = error
        _set_counts(row, state)
        session.add(row)
        session.commit()


def update_draft_row(run_id: int, state: DigestRun) -> None:
    """Refresh a draft row's counts/path in place (status stays 'draft')."""
    with get_session() as session:
        row = session.get(DigestRunRow, run_id)
        if row is None:
            return
        _set_counts(row, state)
        session.add(row)
        session.commit()


def current_draft_id() -> int | None:
    """The id of the day's in-progress draft digest, if one exists (delivery finalizes it)."""
    return _latest_id(RunStatus.draft)


def latest_failed_run_id() -> int | None:
    return _latest_id(RunStatus.failed)


def _latest_id(status: RunStatus) -> int | None:
    with get_session() as session:
        row = session.exec(select(DigestRunRow).where(DigestRunRow.status == status)
                           .order_by(DigestRunRow.id.desc())).first()
        return row.id if row else None


def mark_running(run_id: int, reset_start: bool = False) -> None:
    with get_session() as session:
        row = session.get(DigestRunRow, run_id)
        if row:
            row.status = RunStatus.running
            row.error = None
            # Delivery reuses a draft row born after the *previous* send; restamp so the finalized
            # run is dated by its delivery, not by when the draft first opened (the evening before).
            if reset_start:
                row.started_at = utcnow()
            session.add(row)
            session.commit()


# ---------------------------------------------------------------- delivery window
def last_delivery_at() -> datetime | None:
    """finished_at of the most recent run that actually emailed or sent Telegram."""
    with get_session() as session:
        row = session.exec(
            select(DigestRunRow)
            .where((DigestRunRow.emailed == True) | (DigestRunRow.telegram_sent == True))  # noqa: E712
            .where(DigestRunRow.finished_at.is_not(None))
            .order_by(DigestRunRow.finished_at.desc())
        ).first()
        return row.finished_at if row else None


def delivery_window_hours(floor_hours: int, min_hours: int | None = None) -> int:
    """Hours to look back so a run captures *everything since the last delivery*, not a fixed slice.

    The configured `time_window_hours` is a floor: we extend it to span the gap since the last
    successful delivery (rounded up, +1h margin) so tweets collected between two runs are never
    dropped as "old". `min_hours` lets a one-off catch-up force a wider reach. Cross-day dedup
    still prevents re-sending anything already delivered.
    """
    eff = floor_hours
    last = last_delivery_at()
    if last is not None:
        gap = math.ceil((utcnow() - last).total_seconds() / 3600) + 1
        eff = max(eff, gap)
    if min_hours:
        eff = max(eff, min_hours)
    return eff


# ---------------------------------------------------------------- job runs (collect / process)
def start_job_run(job: str, trigger: str) -> int:
    with get_session() as session:
        row = JobRun(job=job, trigger=trigger)
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id


def finish_job_run(job_run_id: int, primary: int, secondary: int,
                   status: str, error: str | None, digest_path: str | None = None) -> None:
    with get_session() as session:
        row = session.get(JobRun, job_run_id)
        if row is None:
            return
        row.finished_at = utcnow()
        row.primary_count = primary
        row.secondary_count = secondary
        row.status = status
        row.error = error
        row.digest_path = digest_path
        session.add(row)
        session.commit()
