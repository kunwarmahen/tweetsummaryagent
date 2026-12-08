"""Tweet storage: the raw archive (everything scraped), the digested set (cross-day dedup), and
the analytics refreshed from them."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import select

from config import settings
from db.models import DigestStyle, JobRun, RawTweet, Tweet
from db.session import get_session
from state import DigestRun, TweetItem
from timeutil import utcnow

logger = logging.getLogger("pipeline")


def parse_created(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)   # X timestamps are UTC


def archive_raw(run_id: int | None, state: DigestRun) -> int:
    """Append every collected (pre-filter) tweet to the raw archive for later analysis.

    Idempotent (dedup by tweet_id). Called right after collection so the archive captures
    everything even if the run later fails or the tweet is dropped by the filter. Returns the
    number of new rows added.
    """
    if not state.raw_tweets:
        return 0
    with get_session() as session:
        existing = set(session.exec(select(RawTweet.tweet_id)).all())
        added = 0
        for t in state.raw_tweets:
            if t.tweet_id in existing:
                continue
            existing.add(t.tweet_id)
            session.add(RawTweet(
                tweet_id=t.tweet_id, handle=t.handle, author_name=t.author_name,
                text=t.text, url=t.url, created_at=parse_created(t.created_at),
                likes=t.likes, retweets=t.retweets, is_retweet=t.is_retweet,
                reply_to=t.reply_to, is_self_reply=t.is_self_reply, run_id=run_id,
                quote_text=t.quote_text, quote_author=t.quote_author,
                links=" ".join(t.links) or None, card=t.card, truncated=t.truncated,
            ))
            added += 1
        session.commit()
    logger.info("Raw archive: +%d new (%d already archived)", added, len(state.raw_tweets) - added)
    return added


def load_archive_window(hours: int) -> list[TweetItem]:
    """Build a digest's candidate tweet set from the raw archive — no scraping.

    Returns archived tweets created within the last `hours`. The Filter stage still re-applies
    the time window and cross-day dedup, so this only scopes the candidate pool. created_at is
    emitted as tz-aware ISO so the Filter parses it correctly.
    """
    cutoff = utcnow() - timedelta(hours=hours)
    with get_session() as session:
        rows = session.exec(
            select(RawTweet).where(RawTweet.created_at >= cutoff)
            .order_by(RawTweet.created_at.desc())
        ).all()
    items: list[TweetItem] = []
    for r in rows:
        created = r.created_at.replace(tzinfo=timezone.utc).isoformat() if r.created_at else None
        items.append(TweetItem(
            tweet_id=r.tweet_id, handle=r.handle, author_name=r.author_name,
            text=r.text, url=r.url, created_at=created, likes=r.likes,
            retweets=r.retweets, is_retweet=r.is_retweet,
            reply_to=r.reply_to, is_self_reply=r.is_self_reply,
            quote_text=r.quote_text, quote_author=r.quote_author,
            links=(r.links or "").split(), card=r.card, truncated=bool(r.truncated),
        ))
    return items


def persist_tweets(run_id: int, state: DigestRun) -> None:
    """Store digested tweets so they're skipped on future days (cross-day dedup).

    Idempotent: tweet_id is globally unique, so we skip any id already stored. This lets a
    resumed run persist safely even if some ids were recorded earlier.
    """
    with get_session() as session:
        existing = set(session.exec(select(Tweet.tweet_id)).all())
        for t in state.filtered_tweets:
            created = parse_created(t.created_at)
            # Record every source id (a stitched thread covers several) for cross-day dedup.
            for tid in (t.member_ids or [t.tweet_id]):
                if tid in existing:
                    continue
                existing.add(tid)
                session.add(Tweet(
                    tweet_id=tid, handle=t.handle, author_name=t.author_name,
                    text=t.text, url=t.url, created_at=created, likes=t.likes,
                    retweets=t.retweets, is_retweet=t.is_retweet, run_id=run_id,
                ))
        session.commit()


def refresh_daily_stats(run_id: int | None = None) -> None:
    """Rebuild the materialized daily series from the archive. Best-effort."""
    from agents import analytics

    try:
        analytics.recompute_daily_stats()
    except Exception:
        logger.exception("Daily-stats refresh failed for run %s (continuing)", run_id)


def update_trends(run_id: int, state: DigestRun, app_settings, index_themes: bool = True) -> None:
    """Refresh materialized trends after a real run. Best-effort: never fails the run.

    Theme continuity is indexed only for *finalized* (delivered) digests — intraday draft
    refreshes pass index_themes=False so the live draft doesn't pollute theme history.
    Skipped entirely for replays (no new data to aggregate).
    """
    from agents import analytics

    refresh_daily_stats(run_id)

    # Theme continuity is only meaningful for the themed digest style (titles are topics).
    if index_themes and getattr(app_settings, "digest_style", None) == DigestStyle.themed and state.themes:
        try:
            with get_session() as session:
                analytics.index_run_themes(
                    session, run_id, (state.started_at or "")[:10], state.themes,
                    {t.tweet_id: (t.likes + t.retweets) for t in state.filtered_tweets},
                    model=app_settings.embedding_model,
                )
        except Exception:
            logger.exception("Theme indexing failed for run %s (continuing)", run_id)


# ---------------------------------------------------------------- one-off backfills
def backfill_raw_archive() -> int:
    """One-time historical import: populate the raw archive from existing 1_collected snapshots."""
    runs_dir = Path(settings.data_dir) / "runs"
    if not runs_dir.is_dir():
        return 0
    total = 0
    for d in sorted(p for p in runs_dir.iterdir() if p.is_dir()):
        snap = d / "1_collected.json"
        if not snap.is_file():
            continue
        data = json.loads(snap.read_text())
        run_id = data.get("run_id")
        added = archive_raw(run_id if isinstance(run_id, int) else None, DigestRun.from_dict(data))
        if added:
            logger.info("Backfilled %d raw tweets from %s", added, snap)
        total += added
    return total


def backfill_job_runs() -> int:
    """Register interim digest snapshots on disk that predate per-cycle digest logging.

    Each draft refresh has always saved a timestamped HTML, but only since job_runs carried a
    digest_path are they linked, so earlier interim drafts aren't viewable on the Activity page.
    For each unreferenced snapshot we first try to **attach** it to an existing process run that
    logged but never recorded its snapshot (render time within 10 min of the run start) — that
    run keeps its real counts and gains a view link. Only genuinely orphaned files get a fresh
    trigger='backfill' row (counts unrecoverable → UI shows '—'), dated from the file mtime
    (true UTC). Idempotent. Returns the number of new rows added.
    """
    digests_dir = Path(settings.data_dir) / "digests"
    if not digests_dir.is_dir():
        return 0
    with get_session() as session:
        linked = {Path(p).resolve()
                  for p in session.exec(select(JobRun.digest_path)).all() if p}
        orphan_runs = session.exec(
            select(JobRun).where(JobRun.job == "process", JobRun.digest_path.is_(None))
            .order_by(JobRun.started_at)
        ).all()
        snapshots = []
        for f in sorted(digests_dir.glob("digest_*.html")):
            if f.resolve() in linked:
                continue
            mtime = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).replace(microsecond=0)
            snapshots.append((mtime, f))

        attached, added, used = 0, 0, set()
        for mtime, f in snapshots:
            run = next((r for r in orphan_runs if r.id not in used
                        and r.started_at <= mtime <= r.started_at + timedelta(minutes=10)), None)
            if run is not None:
                run.digest_path = str(f)
                session.add(run)
                used.add(run.id)
                attached += 1
            else:
                session.add(JobRun(job="process", trigger="backfill", status="ok",
                                   started_at=mtime, finished_at=mtime, digest_path=str(f)))
                added += 1
        session.commit()
    logger.info("Backfill: attached %d snapshot(s) to existing runs, added %d backfill row(s)",
                attached, added)
    return added
