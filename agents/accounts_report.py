"""Following-list cleanup report: who earns their place in your feed.

Built from the last 30 days: posts saved per account (raw_tweets), how often each made a
delivered digest (pick_history), and your 👍/👎 (pick_feedback). Sent monthly and on /accounts,
with one-tap buttons to exclude an account from scraping or make it a VIP.
"""
from __future__ import annotations

from timeutil import utcnow
import html
from datetime import datetime, timedelta

from sqlalchemy import case
from sqlmodel import func, select

from agents.priority import load_important
from db.models import ExcludedAccount, FollowedAccount, PickFeedback, PickHistory, RawTweet
from db.session import get_session

_NOISY_MIN_POSTS = 15     # "never picked" only means something for accounts that post a lot
_PROMOTE_MIN_PICKS = 3
_LIST_MAX = 6


def build(days: int = 30, now: datetime | None = None) -> dict:
    now = now or utcnow()
    since = now - timedelta(days=days)
    with get_session() as s:
        followed = {r.handle.lower(): r.handle for r in s.exec(select(FollowedAccount)
                    .where(FollowedAccount.last_seen >= now - timedelta(days=3))).all()}
        excluded = {h.lower() for h in s.exec(select(ExcludedAccount.handle)).all()}
        posts = dict(s.exec(select(func.lower(RawTweet.handle), func.count(RawTweet.id))
                            .where(RawTweet.created_at >= since, RawTweet.is_retweet == False)  # noqa: E712
                            .group_by(func.lower(RawTweet.handle))).all())
        picks = dict(s.exec(select(func.lower(PickHistory.handle), func.count(PickHistory.id))
                            .where(PickHistory.delivered_at >= since)
                            .group_by(func.lower(PickHistory.handle))).all())
        votes = {h: (u or 0, d or 0) for h, u, d in s.exec(
            select(func.lower(PickFeedback.handle),
                   func.sum(case((PickFeedback.verdict > 0, 1), else_=0)),
                   func.sum(case((PickFeedback.verdict < 0, 1), else_=0)))
            .where(PickFeedback.updated_at >= now - timedelta(days=90))
            .group_by(func.lower(PickFeedback.handle))).all()}
        if not followed:                       # before the first collect records the list
            followed = {h.lower(): h for h in s.exec(select(RawTweet.handle).distinct()
                        .where(RawTweet.created_at >= since)).all()}
    vip = set(load_important())
    accounts = [{"handle": name, "posts": posts.get(h, 0), "picks": picks.get(h, 0),
                 "up": votes.get(h, (0, 0))[0], "down": votes.get(h, (0, 0))[1], "vip": h in vip}
                for h, name in followed.items() if h not in excluded]
    return {
        "days": days,
        "followed": len(accounts),
        "never_picked": sorted([a for a in accounts if not a["picks"] and not a["vip"]
                                and a["posts"] >= _NOISY_MIN_POSTS], key=lambda a: -a["posts"]),
        "promote": sorted([a for a in accounts if not a["vip"] and a["picks"] >= _PROMOTE_MIN_PICKS],
                          key=lambda a: -a["picks"]),
        "vip_unpicked": sorted([a for a in accounts if a["vip"] and not a["picks"]],
                               key=lambda a: -a["posts"]),
        "disliked": sorted([a for a in accounts if a["down"] >= 2 and a["down"] > a["up"]],
                           key=lambda a: -a["down"]),
        "dormant": sorted([a for a in accounts if not a["posts"]], key=lambda a: a["handle"].lower()),
    }


def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def messages(rep: dict) -> list[tuple[str, dict | None]]:
    """Telegram messages (text, inline keyboard) for a report: one per actionable section."""
    out: list[tuple[str, dict | None]] = [(
        f"🧹 <b>Your following, last {rep['days']} days</b>\n"
        f"{rep['followed']} accounts. Tap a button to act; nothing changes otherwise.", None)]

    def section(title, rows, fmt, action=None):
        rows = rows[:_LIST_MAX]
        if not rows:
            return
        text = f"<b>{title}</b>\n" + "\n".join(fmt(a) for a in rows)
        kb = None
        if action:
            label, prefix = action
            kb = {"inline_keyboard": [[{"text": f"{label} @{a['handle']}",
                                        "callback_data": f"{prefix}:{a['handle']}"[:64]}]
                                      for a in rows]}
        out.append((text, kb))

    section("Lots of posts, never made your digest — exclude from scraping?", rep["never_picked"],
            lambda a: f"@{_esc(a['handle'])}: {a['posts']} posts, 0 picks", ("🚫 Exclude", "exc"))
    section("Picked often — make a VIP?", rep["promote"],
            lambda a: f"@{_esc(a['handle'])}: {a['picks']} picks from {a['posts']} posts", ("⭐ VIP", "vip"))
    section("VIPs that never made the digest", rep["vip_unpicked"],
            lambda a: f"⭐ @{_esc(a['handle'])}: {a['posts']} posts, 0 picks")
    section("You keep 👎-ing these", rep["disliked"],
            lambda a: f"@{_esc(a['handle'])}: 👍 {a['up']} · 👎 {a['down']}", ("🚫 Exclude", "exc"))
    section("Silent (no posts saved)", rep["dormant"], lambda a: f"@{_esc(a['handle'])}")
    if len(out) == 1:
        out.append(("Everything looks healthy — no suggestions this time.", None))
    return out
