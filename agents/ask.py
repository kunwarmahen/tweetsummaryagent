"""/ask — answer a question from your saved tweets, with sources.

Retrieval: archived tweets from the question's time range (today / this week / this month;
default a week) are embedded with nomic-embed-text (cached per tweet), the closest 20 to the
question are handed to the local model, which must answer only from them and cite [n].
"""
from __future__ import annotations

from timeutil import utcnow
import logging
import re
from array import array
from datetime import datetime, timedelta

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
    "accounts they follow). Be concise: a short paragraph or a few bullets. Cite sources inline "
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


def _candidates(days: int, now: datetime) -> list[RawTweet]:
    with get_session() as s:
        rows = s.exec(select(RawTweet).where(RawTweet.created_at >= now - timedelta(days=days),
                                             RawTweet.is_retweet == False)  # noqa: E712
                      .order_by(RawTweet.created_at.desc()).limit(_MAX_CANDIDATES)).all()
    return [r for r in rows if (r.text or "").strip() or r.quote_text or r.card]


def _vectors(rows: list[RawTweet], now: datetime) -> dict[str, list[float]]:
    """Cached vectors for rows, embedding (and caching) any that are missing."""
    ids = [r.tweet_id for r in rows]
    with get_session() as s:
        cached = {e.tweet_id: _unpack(e.vec) for e in
                  s.exec(select(TweetEmbedding).where(TweetEmbedding.tweet_id.in_(ids))).all()}
    missing = [r for r in rows if r.tweet_id not in cached]
    if missing:
        vecs = embed_texts(["search_document: " + full_text(r, 1000) for r in missing])
        with get_session() as s:
            for r, v in zip(missing, vecs):
                if v:
                    cached[r.tweet_id] = v
                    s.add(TweetEmbedding(tweet_id=r.tweet_id, vec=_pack(v)))
            old = s.exec(select(TweetEmbedding)
                         .where(TweetEmbedding.created_at < now - timedelta(days=_KEEP_DAYS))).all()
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
    scored = sorted(((dot(qv, vecs[r.tweet_id]), r) for r in rows if r.tweet_id in vecs),
                    key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:k]]


def answer(question: str, now: datetime | None = None) -> dict:
    """{'answer', 'sources': [RawTweet cited], 'days', 'searched'}; raises nothing on empty."""
    days, q = window_days(question)
    hits = retrieve(q, days, now)
    if not hits:
        return {"answer": f"I don't have saved tweets from the last {days} day(s) to answer that.",
                "sources": [], "days": days, "searched": 0}
    listing = "\n".join(f"[{i + 1}] @{r.handle} ({r.created_at:%b %d}): {full_text(r, 500)}"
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
