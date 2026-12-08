"""Destructive maintenance: delete one run, or wipe all run data (keeping configuration)."""
from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path

from sqlmodel import delete, func, select

from config import settings
from db.models import (DailyStat, DigestRun as DigestRunRow, MetaDigest, RawTweet, RunStatus,
                       ThemeHistory, TopicCluster, Tweet)
from db.session import get_session

from . import locks

logger = logging.getLogger("pipeline")


def delete_run(run_id: int) -> dict | None:
    """Delete a run and everything tied to it: the DB row, its digested + raw tweets, the
    rendered digest HTML, and the snapshot directory. Returns a summary, or None if not found.

    Refuses to delete a run that is currently in progress.
    """
    with get_session() as session:
        row = session.get(DigestRunRow, run_id)
        if row is None:
            logger.warning("delete_run: run %s not found", run_id)
            return None
        if row.status == RunStatus.running:
            raise RuntimeError(f"Run {run_id} is in progress; cannot delete it.")
        digest_path = row.digest_path

        tweets = len(session.exec(select(Tweet.id).where(Tweet.run_id == run_id)).all())
        raw = len(session.exec(select(RawTweet.id).where(RawTweet.run_id == run_id)).all())
        session.exec(delete(Tweet).where(Tweet.run_id == run_id))
        session.exec(delete(RawTweet).where(RawTweet.run_id == run_id))
        session.delete(row)
        session.commit()

    # Remove on-disk artifacts (only within our data dir, to be safe).
    data_dir = Path(settings.data_dir).resolve()
    digest_deleted = False
    if digest_path:
        p = Path(digest_path).resolve()
        if data_dir in p.parents and p.is_file():
            p.unlink()
            digest_deleted = True

    snap_dir = data_dir / "runs" / str(run_id)
    snapshots_deleted = snap_dir.is_dir()
    if snapshots_deleted:
        shutil.rmtree(snap_dir)

    summary = {"run_id": run_id, "tweets": tweets, "raw_tweets": raw,
               "digest_deleted": digest_deleted, "snapshots_deleted": snapshots_deleted}
    logger.info("Deleted run %s: %s", run_id, summary)
    return summary


def reset_runs(backup: bool = True) -> dict:
    """Delete ALL run data, keeping configuration. Returns a summary dict.

    Removes the run-history + tweet + raw-archive + trends tables and the on-disk snapshot dirs
    and rendered digests. KEEPS settings, excluded accounts, per-account limits/VIPs, and topics.
    Refuses while a run is in progress. Optionally backs up the SQLite file first (timestamped).
    """
    if locks.is_running():
        raise RuntimeError("A run is in progress; cannot reset now.")

    # Back up the DB file first so the wipe is reversible.
    backup_path = None
    if backup:
        src = Path(settings.db_path)
        if src.is_file():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")   # local time: a filename for humans
            backup_path = src.with_suffix(src.suffix + f".{stamp}.bak")
            shutil.copy2(src, backup_path)

    # Children before parents so foreign keys never dangle.
    ordered = (ThemeHistory, TopicCluster, MetaDigest, DailyStat, Tweet, RawTweet, DigestRunRow)
    labels = {ThemeHistory: "theme_history", TopicCluster: "theme_clusters",
              MetaDigest: "meta_digests", DailyStat: "daily_stats", Tweet: "tweets",
              RawTweet: "raw_tweets", DigestRunRow: "digest_runs"}
    counts: dict[str, int] = {}
    with get_session() as session:
        for model in ordered:
            counts[labels[model]] = session.exec(select(func.count()).select_from(model)).one()
            session.exec(delete(model))
        session.commit()

    # On-disk artifacts — only ever within our own data dir.
    data_dir = Path(settings.data_dir).resolve()
    removed_dirs = removed_files = 0
    runs_dir = data_dir / "runs"
    if runs_dir.is_dir():
        for p in runs_dir.iterdir():
            if p.is_dir():
                shutil.rmtree(p)
                removed_dirs += 1
            elif p.is_file():
                p.unlink()
                removed_files += 1
    digests_dir = data_dir / "digests"
    if digests_dir.is_dir():
        for p in digests_dir.iterdir():
            if p.is_file():
                p.unlink()
                removed_files += 1

    summary = {"tables": counts, "snapshot_dirs": removed_dirs, "files": removed_files,
               "backup": str(backup_path) if backup_path else None}
    logger.info("Reset runs: %s", summary)
    return summary
