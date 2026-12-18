"""/ask — answer a question from your saved tweets, with sources.

Retrieval: archived tweets from the question's time range (today / this week / this month;
default a week), plus your bookmarks of any age when the range is wider than two days, are
embedded with nomic-embed-text (cached per tweet). The 20 closest to the question are handed
to the local model, which must answer only from them and cite [n].
"""
from __future__ import annotations

from timeutil import utcnow
import logging
import re
from array import array
from datetime import datetime, timedelta
from types import SimpleNamespace

import ollama
from sqlmodel import select

from agents.embed import dot, embed_texts
from agents.util import full_text
from config import settings
from db.models import RawTweet, TweetEmbedding
from db.session import get_session, get_settings

logger = logging.getLogger("ask")

TOP_K = 20
_MAX_CANDIDATES = 4000
_KEEP_DAYS = 35
_SYSTEM = (
    "You answer the reader's question using ONLY the numbered tweets provided (posts from "
    "accounts they follow, and posts they bookmarked). Be concise: a short paragraph or a few bullets. Cite sources inline "
    "as [n]. Attribute claims to the people who made them; don't present opinions as facts. If "
    "the tweets don't cover the question, say so plainly instead of guessing."
)


def window_days(question: str) -> tuple[int, str]:
    """Time range from the question ('30d ...' prefix, or today/yesterday/week/month words)."""
    m = re.match(r"\s*(\d{1,2})d\b\s*(.*)", question, re.S)
    if m:
        return max(1, min(30, int(m.group(1)))), m.group(2).strip()
    q = question.lower()
    if "today" in q or "last 24" in q:
        return 1, question
    if "yesterday" in q:
        return 2, question
    if "month" in q or "30 days" in q:
        return 30, question
    return 7, question


def _pack(v: list[float]) -> bytes:
    return array("f", v).tobytes()


def _unpack(b: bytes) -> list[float]:
    a = array("f")
    a.frombytes(b)
    return a.tolist()


_BM_PREFIX = "bm:"     # bookmark vectors are cached under this key and never pruned by age


def _bookmark_candidates() -> list[SimpleNamespace]:
    """Your bookmarks, whatever their age (they're your library), except dropped ones. Shaped
    like RawTweet for full_text / the answer's sources; the text includes the whole thread."""
    from db.models import Bookmark

    with get_session() as s:
        rows = s.exec(select(Bookmark).where(Bookmark.state != "dropped")).all()
    out = []
    for b in rows:
        text = f"{b.text}\n\n{b.thread_text}".strip() if b.thread_text else (b.text or "")
        if text.strip() or b.quote_text or b.card:
            out.append(SimpleNamespace(tweet_id=b.tweet_id, key=_BM_PREFIX + b.tweet_id, handle=b.handle,
                                       text=text, url=b.url, created_at=b.posted_at, quote_text=b.quote_text,
                                       quote_author=b.quote_author, card=b.card, bookmark=True))
    return out


def _candidates(days: int, now: datetime) -> list:
    with get_session() as s:
        rows = s.exec(select(RawTweet).where(RawTweet.created_at >= now - timedelta(days=days),
                                             RawTweet.is_retweet == False)  # noqa: E712
                      .order_by(RawTweet.created_at.desc()).limit(_MAX_CANDIDATES)).all()
    rows = [r for r in rows if (r.text or "").strip() or r.quote_text or r.card]
    if days <= 2:          # "today" / "yesterday": a two-year-old bookmark isn't an answer
        return rows
    try:
        bms = _bookmark_candidates()
    except Exception:
        logger.exception("Couldn't load bookmarks for /ask")
        bms = []
    marked = {b.tweet_id for b in bms}
    return [r for r in rows if r.tweet_id not in marked] + bms


def _key(r) -> str:
    return getattr(r, "key", None) or r.tweet_id


def _vectors(rows: list[RawTweet], now: datetime) -> dict[str, list[float]]:
    """Cached vectors for rows (keyed by _key), embedding (and caching) any that are missing."""
    ids = [_key(r) for r in rows]
    with get_session() as s:
        cached = {e.tweet_id: _unpack(e.vec) for e in
                  s.exec(select(TweetEmbedding).where(TweetEmbedding.tweet_id.in_(ids))).all()}
    missing = [r for r in rows if _key(r) not in cached]
    if missing:
        vecs = embed_texts(["search_document: " + full_text(r, 1000) for r in missing])
        with get_session() as s:
            for r, v in zip(missing, vecs):
                if v:
                    cached[_key(r)] = v
                    s.add(TweetEmbedding(tweet_id=_key(r), vec=_pack(v)))
            old = s.exec(select(TweetEmbedding)
                         .where(TweetEmbedding.created_at < now - timedelta(days=_KEEP_DAYS),
                                TweetEmbedding.tweet_id.not_like(_BM_PREFIX + "%"))).all()
            for e in old:
                s.delete(e)
            s.commit()
        logger.info("Embedded %d new tweets for /ask (pruned %d old)", len(missing), len(old))
    return cached


def retrieve(question: str, days: int, now: datetime | None = None, k: int = TOP_K) -> list[RawTweet]:
    now = now or utcnow()
    rows = _candidates(days, now)
    if not rows:
        return []
    vecs = _vectors(rows, now)
    qv = embed_texts(["search_query: " + question])[0]
    if not qv:
        return []
    scored = sorted(((dot(qv, vecs[_key(r)]), r) for r in rows if _key(r) in vecs),
                    key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:k]]


def answer(question: str, now: datetime | None = None) -> dict:
    """{'answer', 'sources': [RawTweet cited], 'days', 'searched'}; raises nothing on empty."""
    days, q = window_days(question)
    hits = retrieve(q, days, now)
    if not hits:
        return {"answer": f"I don't have saved tweets from the last {days} day(s) to answer that.",
                "sources": [], "days": days, "searched": 0}
    def when(r):
        tag = "bookmarked" if getattr(r, "bookmark", False) else ""
        date = f"{r.created_at:%b %d, %Y}" if r.created_at else ""
        return ", ".join(x for x in (date, tag) if x)

    listing = "\n".join(f"[{i + 1}] @{r.handle} ({when(r)}): {full_text(r, 500)}"
                        for i, r in enumerate(hits))
    with get_session() as s:
        model = get_settings(s).ollama_model
    resp = ollama.Client(host=settings.ollama_url).chat(
        model=model,
        messages=[{"role": "system", "content": _SYSTEM},
                  {"role": "user", "content": f"Tweets:\n{listing}\n\nQuestion: {q}"}],
        options={"temperature": 0.2, "num_ctx": 8192},
    )
    text = (resp["message"]["content"] or "").strip()
    nums = sorted({int(n) for grp in re.findall(r"\[([\d,\s]+)\]", text)
                   for n in re.findall(r"\d+", grp)})        # "[1]" and "[1, 4, 19]"
    cited = [hits[n - 1] for n in nums if 1 <= n <= len(hits)]
    return {"answer": text, "sources": cited, "hits": hits, "days": days, "searched": len(hits)}
