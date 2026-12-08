"""Two-way Telegram bot — 👍/👎 button presses plus a few commands, over one long-poll loop.

A daemon thread (started from the FastAPI lifespan) long-polls getUpdates, so a button press
is acknowledged within about a second (Telegram rejects answers after ~15s) and commands
reply right away. Only the configured chat is served; everyone else is ignored.

Commands:
  /more [n]        the next-best tweets that didn't make the last digest (votable)
  /search <words>  search the archive; add @handle to restrict to one account
  /who <handle>    an account's recent tweets, volume, and your votes on it
  /help            this list
"""
from __future__ import annotations

import html
import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlmodel import func, select

from agents import feedback, telegram
from config import settings
from db.models import DigestRun as DigestRunRow, PickFeedback, RawTweet, RunStatus
from db.session import get_session, get_settings

logger = logging.getLogger("bot")

LONG_POLL_SECONDS = 50
_MORE_DEFAULT, _MORE_MAX = 5, 10
_SEARCH_LIMIT = 8
_WHO_RECENT = 5
_SNIPPET = 220

HELP = (
    "📡 <b>Radar bot</b>\n"
    "/more — next-best tweets that didn't make the last digest (add a number, e.g. /more 8)\n"
    "/search words — search your saved tweets (add @handle to narrow to one account)\n"
    "/who handle — an account's recent tweets and how you've rated it\n"
    "Tap 👍/👎 under any pick to teach the radar your taste."
)

_stop = threading.Event()
_thread: threading.Thread | None = None
# /more paging: how many skipped tweets have been shown for each delivered run. In-memory on
# purpose — after a restart /more simply starts again from the best of the rest.
_more_cursor: dict[int, int] = {}


# ---------------------------------------------------------------- helpers
def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def _tz() -> ZoneInfo:
    try:
        with get_session() as s:
            return ZoneInfo(get_settings(s).timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _when(dt: datetime | None, tz: ZoneInfo) -> str:
    if not dt:
        return ""
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%b %d")


def _line(handle: str, text: str, url: str | None, extra: str = "") -> str:
    from agents.util import tidy_tweet_text

    who = f'<a href="{_esc(url)}">@{_esc(handle)}</a>' if url else f"@{_esc(handle)}"
    snippet = _esc(tidy_tweet_text(text or "").replace("\n", " ")[:_SNIPPET])
    return f"{who}{(' · ' + extra) if extra else ''}\n{snippet}"


def _send_long(token: str, chat_id: str, header: str, blocks: list[str]) -> None:
    """Send header + blocks, splitting across messages under Telegram's length limit."""
    msg = header
    for b in blocks:
        if len(msg) + len(b) + 2 > telegram._MAX_LEN:
            telegram.send_message(token, chat_id, msg)
            msg = b
        else:
            msg += "\n\n" + b
    telegram.send_message(token, chat_id, msg)


# ---------------------------------------------------------------- commands
def _latest_delivered_run() -> int | None:
    with get_session() as s:
        return s.exec(select(DigestRunRow.id)
                      .where(DigestRunRow.status == RunStatus.success,
                             DigestRunRow.source_run_id.is_(None))
                      .order_by(DigestRunRow.id.desc())).first()


def skipped_ranked(run_id: int) -> tuple[list, dict[str, float]]:
    """The tweets the run's radar scored but didn't pick, best first (same order as the
    digest's 'didn't make the cut' list)."""
    from state import load_latest_snapshot

    loaded = load_latest_snapshot(settings.data_dir, run_id)
    if not loaded:
        return [], {}
    st, _ = loaded
    picked = {i for th in st.themes for i in th.tweet_ids}
    scores = st.tweet_scores or {}
    return sorted((t for t in st.filtered_tweets if t.tweet_id not in picked),
                  key=lambda t: (scores.get(t.tweet_id, 0.0), t.likes + t.retweets),
                  reverse=True), scores


def cmd_more(token: str, chat_id: str, arg: str) -> None:
    n = int(arg) if arg.strip().isdigit() else _MORE_DEFAULT
    n = max(1, min(n, _MORE_MAX))
    run_id = _latest_delivered_run()
    tweets, scores = skipped_ranked(run_id) if run_id else ([], {})
    if not tweets:
        telegram.send_message(token, chat_id, "No skipped tweets from a delivered digest yet.")
        return
    start = _more_cursor.get(run_id, 0)
    batch = tweets[start:start + n]
    if not batch:
        telegram.send_message(token, chat_id,
                              f"That's everything — all {len(tweets)} skipped tweets shown. "
                              "Send /more again to start over from the top.")
        _more_cursor[run_id] = 0
        return
    _more_cursor[run_id] = start + len(batch)
    left = len(tweets) - _more_cursor[run_id]
    telegram.send_message(token, chat_id,
                          f"🔎 Skipped #{start + 1}–{start + len(batch)} of {len(tweets)} "
                          f"from the last digest. 👍 the ones that should have made it.")
    for t in batch:
        score = scores.get(t.tweet_id)
        extra = f"scored {score:g}/10" if score is not None else ""
        telegram.send_message(token, chat_id, _line(t.handle, t.text, t.url, extra),
                              reply_markup=telegram.feedback_keyboard(t.tweet_id), silent=True)
    if left:
        telegram.send_message(token, chat_id, f"{left} more — send /more to keep going.", silent=True)


def search(query: str, limit: int = _SEARCH_LIMIT) -> list[RawTweet]:
    """Archive search: every word must appear (case-insensitive); '@handle' narrows the author."""
    words, handle = [], None
    for tok in query.split():
        if tok.startswith("@") and len(tok) > 1:
            handle = tok[1:]
        else:
            words.append(tok)
    q = select(RawTweet)
    if handle:
        q = q.where(func.lower(RawTweet.handle) == handle.lower())
    for w in words:
        q = q.where(RawTweet.text.contains(w, autoescape=True))
    if not words and not handle:
        return []
    with get_session() as s:
        return list(s.exec(q.order_by(RawTweet.created_at.desc()).limit(limit)).all())


def cmd_search(token: str, chat_id: str, arg: str) -> None:
    if not arg.strip():
        telegram.send_message(token, chat_id, "Usage: /search nvidia export  (or /search @handle words)")
        return
    rows = search(arg)
    if not rows:
        telegram.send_message(token, chat_id, f"No saved tweets match <b>{_esc(arg)}</b>.")
        return
    tz = _tz()
    blocks = [_line(r.handle, r.text, r.url, _when(r.created_at, tz)) for r in rows]
    _send_long(token, chat_id, f"🔍 <b>{_esc(arg)}</b> — {len(rows)} newest matches", blocks)


def who(handle: str, days: int = 30) -> dict | None:
    handle = handle.lstrip("@").strip()
    if not handle:
        return None
    since = datetime.utcnow() - timedelta(days=days)
    with get_session() as s:
        recent = s.exec(select(RawTweet).where(func.lower(RawTweet.handle) == handle.lower())
                        .order_by(RawTweet.created_at.desc()).limit(_WHO_RECENT)).all()
        if not recent:
            return None
        count = s.exec(select(func.count(RawTweet.id))
                       .where(func.lower(RawTweet.handle) == handle.lower(),
                              RawTweet.created_at >= since)).one()
        votes = s.exec(select(PickFeedback.verdict)
                       .where(func.lower(PickFeedback.handle) == handle.lower())).all()
    bias = feedback.load_profile().account_bias.get(handle.lower(), 0.0)
    return {"handle": recent[0].handle, "recent": recent, "count": count, "days": days,
            "up": sum(1 for v in votes if v > 0), "down": sum(1 for v in votes if v < 0),
            "bias": bias}


def cmd_who(token: str, chat_id: str, arg: str) -> None:
    info = who(arg)
    if info is None:
        telegram.send_message(token, chat_id,
                              "Usage: /who handle" if not arg.strip()
                              else f"No saved tweets from @{_esc(arg.lstrip('@'))}.")
        return
    tz = _tz()
    rating = f"👍 {info['up']} · 👎 {info['down']}"
    if info["bias"]:
        rating += f" → radar nudges its tweets {info['bias']:+.1f}"
    header = (f"👤 <b>@{_esc(info['handle'])}</b>\n"
              f"{info['count']} tweets saved in the last {info['days']} days · your votes: {rating}")
    blocks = [_line(r.handle, r.text, r.url, _when(r.created_at, tz)) for r in info["recent"]]
    _send_long(token, chat_id, header, blocks)


COMMANDS = {"more": cmd_more, "search": cmd_search, "who": cmd_who,
            "help": lambda tok, chat, arg: telegram.send_message(tok, chat, HELP),
            "start": lambda tok, chat, arg: telegram.send_message(tok, chat, HELP)}


def handle_message(token: str, chat_id: str, msg: dict) -> bool:
    """Dispatch a /command from our chat. Returns True if one was handled."""
    if str((msg.get("chat") or {}).get("id")) != str(chat_id):
        return False
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return False
    head, _, arg = text.partition(" ")
    name = head[1:].split("@", 1)[0].lower()          # '/more@MyBot' in group chats
    fn = COMMANDS.get(name)
    if fn is None:
        telegram.send_message(token, chat_id, "Unknown command.\n\n" + HELP)
        return True
    logger.info("Bot command /%s %s", name, arg)
    fn(token, chat_id, arg)
    return True


# ---------------------------------------------------------------- the loop
def poll_once(token: str, chat_id: str, timeout: int = LONG_POLL_SECONDS) -> int:
    """One getUpdates round: handle presses + commands, persist the offset. Returns the number
    of updates handled. Raises on a failed fetch so the loop can back off."""
    with get_session() as s:
        offset = get_settings(s).telegram_update_offset or 0
    updates = telegram.poll_updates(token, offset=offset or None, timeout=timeout)
    if updates is None:
        raise RuntimeError("getUpdates failed")
    if not updates:
        return 0
    for u in updates:
        try:
            if u.get("callback_query"):
                feedback.handle_press(token, chat_id, u["callback_query"])
            elif u.get("message"):
                handle_message(token, chat_id, u["message"])
        except Exception:
            # Never let one bad update wedge the loop: log it and move past it.
            logger.exception("Failed to handle Telegram update %s", u.get("update_id"))
    with get_session() as s:
        cfg = get_settings(s)
        cfg.telegram_update_offset = max(int(x.get("update_id", 0)) for x in updates) + 1
        s.add(cfg)
        s.commit()
    return len(updates)


_MENU = [{"command": "more", "description": "Next-best tweets that didn't make the digest"},
         {"command": "search", "description": "Search your saved tweets"},
         {"command": "who", "description": "An account's recent tweets and your votes"},
         {"command": "help", "description": "What this bot can do"}]


def _loop(token: str, chat_id: str) -> None:
    backoff = 5
    telegram._call(token, "setMyCommands", {"commands": _MENU})   # the '/' menu in the chat
    logger.info("Telegram bot listening (long-poll %ds)", LONG_POLL_SECONDS)
    while not _stop.is_set():
        try:
            poll_once(token, chat_id)
            backoff = 5
        except Exception as e:
            logger.warning("Telegram poll failed (%s); retrying in %ds", e, backoff)
            _stop.wait(backoff)
            backoff = min(backoff * 2, 300)


def start() -> None:
    """Start the listener thread if Telegram is configured (idempotent)."""
    global _thread
    token, chat_id = settings.telegram_bot_token, settings.telegram_chat_id
    if not (token and chat_id) or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(token, chat_id), name="telegram-bot", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
