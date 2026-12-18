"""Reader feedback — 👍/👎 on radar picks, fed back into scoring so radar learns your taste.

Votes arrive from two places: inline buttons under each Telegram pick (long-polled by
`agents.bot`, see `handle_press`) and buttons injected into the web digest viewer (POST /feedback). Each is
stored as one `PickFeedback` row per tweet (latest vote wins).

Scoring uses the last `WINDOW_DAYS` of votes in two ways (see Summarizer._summarize_radar):
  1. few-shot examples — recent liked/disliked tweets go into the scoring prompt, so the model
     learns *what kind* of tweet you value, not just who wrote it;
  2. a per-account bias — a small, smoothed, capped nudge added to the model's 0-10 score, so a
     handle you keep 👎-ing sinks and one you keep 👍-ing rises, even when the model is noisy.
With no votes the profile is empty and radar behaves exactly as before (the cold start).
"""
from __future__ import annotations

from timeutil import utcnow
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import select

from db.models import PickFeedback, RawTweet
from db.session import get_session

logger = logging.getLogger("feedback")

WINDOW_DAYS = 30          # older votes are ignored, so the profile tracks your current taste
_EXAMPLES_PER_SIDE = 5    # liked / disliked tweets shown to the scoring model
_EXAMPLE_CHARS = 160
_BIAS_SCALE = 2.0         # bias = scale * net / (votes + 2)   (the +2 damps one-off votes)
_BIAS_MAX = 1.5           # never move a 0-10 score by more than this
_BM_STEP, _BM_MAX = 0.2, 0.6   # bookmarks: +0.2 per bookmark of an account past the first, up to +0.6
_BM_MIN_WORTH = 5.0       # a bookmark the ranking found low-value says little about your taste


@dataclass
class FeedbackProfile:
    liked: list[tuple[str, str]] = field(default_factory=list)      # (handle, text), newest first
    disliked: list[tuple[str, str]] = field(default_factory=list)
    account_bias: dict[str, float] = field(default_factory=dict)    # handle_lower -> score nudge

    @property
    def empty(self) -> bool:
        return not (self.liked or self.disliked)

    def prompt_block(self) -> str:
        """Few-shot text appended to the scoring system prompt ('' when there's no feedback)."""
        if self.empty:
            return ""

        def fmt(rows):
            return "\n".join(f"- @{h}: {(t or '').replace(chr(10), ' ')[:_EXAMPLE_CHARS]}"
                             for h, t in rows)

        parts = ["\nThis reader has rated past picks. Learn their taste from these examples "
                 "(the kind of tweet, not just the account):"]
        if self.liked:
            parts.append("They found these VALUABLE (score similar tweets higher):\n" + fmt(self.liked))
        if self.disliked:
            parts.append("They found these NOT worth their time (score similar tweets lower):\n"
                         + fmt(self.disliked))
        return "\n".join(parts)

    def adjust(self, handle: str, score: float) -> float:
        """Apply the per-account nudge, clamped to the 0-10 scale."""
        b = self.account_bias.get((handle or "").lower(), 0.0)
        return max(0.0, min(10.0, score + b)) if b else score


def _bias(up: int, down: int) -> float:
    raw = _BIAS_SCALE * (up - down) / (up + down + 2)
    return max(-_BIAS_MAX, min(_BIAS_MAX, raw))


def record(tweet_id: str, verdict: int, source: str = "web") -> PickFeedback | None:
    """Store (or flip) the vote for a tweet. verdict: +1, -1, or 0 to clear. Returns the row."""
    tweet_id = str(tweet_id or "").strip()
    if not tweet_id or verdict not in (-1, 0, 1):
        return None
    now = utcnow()
    with get_session() as s:
        row = s.exec(select(PickFeedback).where(PickFeedback.tweet_id == tweet_id)).first()
        if verdict == 0:
            if row:
                s.delete(row)
                s.commit()
            return None
        if row is None:
            raw = s.exec(select(RawTweet).where(RawTweet.tweet_id == tweet_id)).first()
            row = PickFeedback(tweet_id=tweet_id, handle=raw.handle if raw else "",
                               text=raw.text if raw else "", created_at=now)
        row.verdict, row.source, row.updated_at = verdict, source, now
        s.add(row)
        s.commit()
        s.refresh(row)
        logger.info("Feedback %s on tweet %s (@%s) via %s",
                    "👍" if verdict > 0 else "👎", tweet_id, row.handle, source)
        return row


def verdicts(tweet_ids: list[str]) -> dict[str, int]:
    """Current vote per tweet id (only those that have one) — used to pre-fill the web buttons."""
    if not tweet_ids:
        return {}
    with get_session() as s:
        rows = s.exec(select(PickFeedback).where(PickFeedback.tweet_id.in_(tweet_ids))).all()
    return {r.tweet_id: r.verdict for r in rows}


def bookmark_signal() -> tuple[dict[str, float], list[tuple[str, str]]]:
    """What your X bookmarks say about your taste: a small boost for accounts you bookmark
    repeatedly, and the posts you marked read as liked examples (newest first).

    Dropped bookmarks and ones ranked low-value don't count. Fails open to nothing.
    """
    from sqlmodel import func

    from db.models import Bookmark

    try:
        with get_session() as s:
            keep = (Bookmark.state != "dropped") & (Bookmark.worth.is_(None) | (Bookmark.worth >= _BM_MIN_WORTH))
            counts = s.exec(select(func.lower(Bookmark.handle), func.count(Bookmark.id))
                            .where(keep).group_by(func.lower(Bookmark.handle))).all()
            read = s.exec(select(Bookmark.handle, Bookmark.text).where(Bookmark.state == "read")
                          .order_by(Bookmark.done_at.desc()).limit(_EXAMPLES_PER_SIDE)).all()
    except Exception:
        logger.exception("Could not load bookmarks for the radar; scoring without them")
        return {}, []
    bias = {h: min(_BM_MAX, _BM_STEP * (n - 1)) for h, n in counts if h and n >= 2}
    return bias, [(h, t) for h, t in read if t]


def load_profile(days: int = WINDOW_DAYS) -> FeedbackProfile:
    """Build the scoring profile from recent votes. Fails open to an empty profile."""
    try:
        since = utcnow() - timedelta(days=days)
        with get_session() as s:
            rows = s.exec(select(PickFeedback).where(PickFeedback.updated_at >= since)
                          .order_by(PickFeedback.updated_at.desc())).all()
    except Exception:
        logger.exception("Could not load feedback; scoring without it")
        return FeedbackProfile()

    prof = FeedbackProfile()
    tally: dict[str, list[int]] = {}
    for r in rows:
        side = prof.liked if r.verdict > 0 else prof.disliked
        if r.text and len(side) < _EXAMPLES_PER_SIDE:
            side.append((r.handle, r.text))
        if r.handle:
            up_down = tally.setdefault(r.handle.lower(), [0, 0])
            up_down[0 if r.verdict > 0 else 1] += 1
    prof.account_bias = {h: _bias(u, d) for h, (u, d) in tally.items() if u != d}
    bm_bias, bm_read = bookmark_signal()
    for h, b in bm_bias.items():
        prof.account_bias[h] = max(-_BIAS_MAX, min(_BIAS_MAX, prof.account_bias.get(h, 0.0) + b))
    for ex in bm_read:      # read bookmarks fill any free liked-example slots
        if len(prof.liked) >= _EXAMPLES_PER_SIDE:
            break
        if ex not in prof.liked:
            prof.liked.append(ex)
    return prof


def stats(days: int = WINDOW_DAYS) -> dict:
    """Summary for the dashboard: vote counts and the accounts most nudged up/down."""
    prof = load_profile(days)
    since = utcnow() - timedelta(days=days)
    with get_session() as s:
        rows = s.exec(select(PickFeedback).where(PickFeedback.updated_at >= since)).all()
    ranked = sorted(prof.account_bias.items(), key=lambda kv: kv[1], reverse=True)
    return {
        "up": sum(1 for r in rows if r.verdict > 0),
        "down": sum(1 for r in rows if r.verdict < 0),
        "boosted": [(h, round(b, 2)) for h, b in ranked if b > 0][:5],
        "sunk": [(h, round(b, 2)) for h, b in reversed(ranked) if b < 0][:5],
        "days": days,
    }


# ---------------------------------------------------------------- Telegram button presses
def handle_callback(data: str) -> tuple[int, str] | None:
    """Parse our callback_data ('fb:+:<id>' / 'fb:-:<id>') -> (verdict, tweet_id)."""
    parts = (data or "").split(":", 2)
    if len(parts) != 3 or parts[0] != "fb" or parts[1] not in ("+", "-") or not parts[2]:
        return None
    return (1 if parts[1] == "+" else -1), parts[2]


def handle_press(token: str, chat_id: str, cq: dict) -> bool:
    """Handle one inline-button press (a Telegram callback_query). Returns True if a vote was
    recorded. Presses from any chat but the configured one are acknowledged and ignored (anyone
    can find a bot and press a forwarded button). Called by agents.bot's long-poll loop."""
    from agents import telegram

    msg = cq.get("message") or {}
    parsed = handle_callback(cq.get("data", ""))
    if str((msg.get("chat") or {}).get("id")) != str(chat_id) or not parsed:
        telegram.answer_callback(token, cq["id"], "")
        return False
    verdict, tweet_id = parsed
    # Acknowledge first: Telegram only accepts an answer for ~15s after the tap.
    telegram.answer_callback(token, cq["id"],
                             "👍 More like this" if verdict > 0 else "👎 Less like this")
    record(tweet_id, verdict, source="telegram")
    if msg.get("message_id"):
        telegram.edit_reply_markup(token, chat_id, msg["message_id"],
                                   telegram.feedback_keyboard(tweet_id, verdict))
    return True
