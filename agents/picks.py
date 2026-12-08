"""Delivered radar picks: recorded at delivery, then used for continuing-story labels and the
accounts report.

A pick "continues a story" when its text is semantically close to a pick delivered in the last
few days (cosine of nomic-embed-text unit vectors over FOLLOW_THRESHOLD). The label quotes the
earlier pick's why-line so you can tell at a glance it's an update, not news.
"""
from __future__ import annotations

from timeutil import utcnow
import json
import logging
from datetime import datetime, timedelta

from sqlmodel import select

from agents.embed import dot, embed_texts
from agents.util import full_text
from db.models import DigestRun as DigestRunRow, DigestStyle, PickHistory, RunStatus
from db.session import get_session

logger = logging.getLogger("picks")

FOLLOW_DAYS = 7
FOLLOW_THRESHOLD = 0.80     # tuned on 948 delivered picks: >=0.80 is mostly the same story


def _same_series(a: str, b: str) -> bool:
    """Recurring templated posts ('Key Events This Week: …') look alike but aren't one story."""
    wa, wb = (a or "").lower().split()[:4], (b or "").lower().split()[:4]
    return len(wa) == 4 and wa == wb


def _pick_rows(state) -> list[tuple]:
    """(theme, tweet) for each single-tweet radar pick in a state."""
    by_id = {t.tweet_id: t for t in state.filtered_tweets}
    out = []
    for th in state.themes:
        if len(th.tweet_ids) == 1 and th.tweet_ids[0] in by_id:
            out.append((th, by_id[th.tweet_ids[0]]))
    return out


def record_delivered(run_id: int, state, delivered_at: datetime | None = None) -> int:
    """Store a delivered run's picks (idempotent per run+tweet). Returns rows added."""
    rows = _pick_rows(state)
    if not rows:
        return 0
    with get_session() as s:
        have = set(s.exec(select(PickHistory.tweet_id).where(PickHistory.run_id == run_id)).all())
    rows = [(th, t) for th, t in rows if t.tweet_id not in have]
    if not rows:
        return 0
    texts = [full_text(t, 1000) for _, t in rows]
    vecs = embed_texts(texts)
    when = delivered_at or utcnow()
    with get_session() as s:
        for (th, t), text, v in zip(rows, texts, vecs):
            s.add(PickHistory(run_id=run_id, tweet_id=t.tweet_id, handle=t.handle, why=th.summary or "",
                              text=text, url=t.url, score=th.score, boost=getattr(th, "boost", 0.0),
                              delivered_at=when, embedding=json.dumps(v) if v else None))
        s.commit()
    return len(rows)


def backfill() -> int:
    """Record picks of past delivered radar runs from their snapshots. Returns rows added."""
    from config import settings
    from state import load_latest_snapshot

    with get_session() as s:
        runs = s.exec(select(DigestRunRow).where(DigestRunRow.status == RunStatus.success,
                                                 DigestRunRow.source_run_id.is_(None),
                                                 DigestRunRow.digest_style == DigestStyle.radar)
                      .order_by(DigestRunRow.id)).all()
    added = 0
    for r in runs:
        loaded = load_latest_snapshot(settings.data_dir, r.id)
        if loaded:
            added += record_delivered(r.id, loaded[0], delivered_at=r.started_at)
    logger.info("Pick history backfill: +%d picks from %d runs", added, len(runs))
    return added


def follow_ups(tweets: list, now: datetime | None = None, days: int = FOLLOW_DAYS,
               threshold: float = FOLLOW_THRESHOLD) -> dict[str, str]:
    """{tweet_id: "earlier why-line · Mon"} for tweets that continue a recently delivered pick."""
    if not tweets:
        return {}
    now = now or utcnow()
    try:
        with get_session() as s:
            prior = s.exec(select(PickHistory).where(PickHistory.delivered_at >= now - timedelta(days=days),
                                                     PickHistory.embedding.is_not(None))).all()
    except Exception:
        logger.exception("Could not load pick history")
        return {}
    ids = {t.tweet_id for t in tweets}
    prior = [p for p in prior if p.tweet_id not in ids]        # a re-shown tweet isn't a follow-up
    if not prior:
        return {}
    pvecs = [(p, json.loads(p.embedding)) for p in prior]
    out = {}
    for t, v in zip(tweets, embed_texts([full_text(t, 1000) for t in tweets])):
        if not v:
            continue
        cands = [(p, dot(v, pv)) for p, pv in pvecs
                 if not (p.handle.lower() == t.handle.lower() and _same_series(p.text, full_text(t)))]
        if not cands:
            continue
        best, sim = max(cands, key=lambda x: x[1])
        if sim >= threshold:
            out[t.tweet_id] = f"{best.why or best.text[:100]} · {best.delivered_at:%a}"
    return out
