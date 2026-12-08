"""Instant alerts: push a fresh, important VIP post right away instead of at the next digest.

Runs after each collect. Candidates are this collect's posts from VIP (important) accounts,
created in the last FRESH_HOURS, not already alerted and not already digested. They're stitched
into threads, scored by the same radar scorer (incl. your 👍/👎 profile), and anything at or
above the threshold (default 9/10) is sent with its why-line and vote buttons — at most
MAX_PER_RUN per collect so a busy news day can't turn into a stream of pings.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlmodel import select

from db.models import InstantAlert, Tweet
from db.session import get_session

logger = logging.getLogger("instant")

FRESH_HOURS = 6
MAX_PER_RUN = 3


def candidates(tweets: list, important: set[str], now: datetime | None = None) -> list:
    now = now or datetime.now(timezone.utc)
    fresh = []
    for t in tweets:
        if t.is_retweet or t.handle.lower() not in important or not t.created_at:
            continue
        created = datetime.fromisoformat(t.created_at.replace("Z", "+00:00"))
        if created >= now - timedelta(hours=FRESH_HOURS) and (t.text or t.quote_text or t.card):
            fresh.append(t)
    if not fresh:
        return []
    ids = [t.tweet_id for t in fresh]
    with get_session() as s:
        done = set(s.exec(select(InstantAlert.tweet_id).where(InstantAlert.tweet_id.in_(ids))).all())
        done |= set(s.exec(select(Tweet.tweet_id).where(Tweet.tweet_id.in_(ids))).all())
    return [t for t in fresh if t.tweet_id not in done]


def check(ctx, tweets: list) -> int:
    """Score this collect's fresh VIP posts and push the standouts. Returns alerts sent."""
    from agents import telegram
    from agents.feedback import load_profile
    from agents.priority import load_important
    from agents.summarizer import Summarizer
    from agents.threader import ThreadStitcher
    from state import DigestRun, ThemeCluster

    aps = ctx.app_settings
    cfg = ctx.config
    if not getattr(aps, "instant_alerts", False) or not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        return 0
    important = load_important()
    pool = candidates(tweets, set(important))
    if not pool:
        return 0
    st = DigestRun()
    st.filtered_tweets = pool
    ThreadStitcher(ctx).run(st)                       # a thread is one alert, not five
    sm = Summarizer(ctx)
    scores = sm._score_tweets(st.filtered_tweets, sm._topics(), load_profile())
    threshold = float(getattr(aps, "instant_alert_threshold", 9.0) or 9.0)
    hits = sorted((t for t in st.filtered_tweets if scores.get(t.tweet_id, 0) >= threshold),
                  key=lambda t: scores[t.tweet_id], reverse=True)[:MAX_PER_RUN]
    logger.info("Instant alerts: %d fresh VIP posts scored, %d at/above %.1f",
                len(st.filtered_tweets), len(hits), threshold)
    if not hits:
        return 0
    whys = sm._why_lines(hits)
    sent = 0
    for t in hits:
        theme = {"summary": whys.get(t.tweet_id) or (t.text or "")[:120], "tweets": [t]}
        text = "⚡ <b>Don't wait for the digest</b>\n" + telegram.format_radar_pick(theme, important)
        if telegram.send_message(cfg.telegram_bot_token, cfg.telegram_chat_id, text,
                                 reply_markup=telegram.feedback_keyboard(t.tweet_id)):
            sent += 1
            with get_session() as s:
                for member in (t.member_ids or [t.tweet_id]):
                    if not s.exec(select(InstantAlert).where(InstantAlert.tweet_id == member)).first():
                        s.add(InstantAlert(tweet_id=member, handle=t.handle, score=scores[t.tweet_id]))
                s.commit()
    return sent
