"""Two-way Telegram bot — 👍/👎 button presses plus a few commands, over one long-poll loop.

A daemon thread (started from the FastAPI lifespan) long-polls getUpdates, so a button press
is acknowledged within about a second (Telegram rejects answers after ~15s) and commands
reply right away. Only the configured chat is served; everyone else is ignored.

Commands:
  /more [n]        the next-best tweets that didn't make the last digest (votable)
  /search <words>  search the archive; add @handle to restrict to one account
  /who [name]      an account's recent tweets, volume, and your votes on it. Loose names
                   work ('semi' finds @SemiAnalysis_); several matches come back as buttons;
                   bare /who offers buttons for your key accounts; replying /who to a pick
                   looks up that pick's author
  /bookmarks [type] [n]  the next bookmark(s) from your pile, with a TL;DR; type is
                   read, try, ref or quick
  /help            this list
"""
from __future__ import annotations

from timeutil import utcnow
import html
import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case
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
    "/search words — search your saved tweets and bookmarks (add @handle to narrow to one account)\n"
    "/who name — an account's recent tweets and how you've rated it (part of a name is fine; "
    "or reply to a pick with /who)\n"
    "/ask question — answered from your saved tweets, with sources (e.g. /ask what's new with Nvidia this week)\n"
    "/accounts — which followed accounts never make your digest, and which deserve VIP\n"
    "/bookmarks — the next bookmark from your pile, with a TL;DR (add a number for more, up to 5; "
    "add read, try, ref or quick for one type, e.g. /bookmarks try)\n"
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
    if handle:
        resolved = resolve_handle(handle)
        handle = resolved[0] if len(resolved) == 1 else handle
    q = select(RawTweet)
    if handle:
        q = q.where(func.lower(RawTweet.handle) == handle.lower())
    for w in words:   # a word may be in the post itself, the post it quotes, or its link preview
        q = q.where(RawTweet.text.contains(w, autoescape=True)
                    | RawTweet.quote_text.contains(w, autoescape=True)
                    | RawTweet.card.contains(w, autoescape=True))
    if not words and not handle:
        return []
    with get_session() as s:
        return list(s.exec(q.order_by(RawTweet.created_at.desc()).limit(limit)).all())


def cmd_search(token: str, chat_id: str, arg: str) -> None:
    if not arg.strip():
        telegram.send_message(token, chat_id, "Usage: /search nvidia export  (or /search @handle words)")
        return
    from agents import bookmarks

    rows = search(arg)
    try:
        saved = bookmarks.search(arg)
    except Exception:
        logger.exception("Bookmark search failed")
        saved = []
    if not rows and not saved:
        telegram.send_message(token, chat_id, f"No saved tweets or bookmarks match <b>{_esc(arg)}</b>.")
        return
    tz = _tz()
    blocks = [_line(r.handle, r.text, r.url, _when(r.created_at, tz)) for r in rows]
    if saved:
        blocks.append("🔖 <b>In your bookmarks</b>")
        blocks += [_line(b.handle, b.tldr or b.text, b.url, _when(b.posted_at, tz)) for b in saved]
    head = f"🔍 <b>{_esc(arg)}</b> — {len(rows)} newest matches" + (f", {len(saved)} bookmarks" if saved else "")
    _send_long(token, chat_id, head, blocks)


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _known_accounts() -> list[tuple[str, str, int]]:
    """(handle, display name, tweets saved in the last 30 days) for every archived account."""
    since = utcnow() - timedelta(days=30)
    recent = func.sum(case((RawTweet.created_at >= since, 1), else_=0))
    with get_session() as s:
        rows = s.exec(select(RawTweet.handle, func.max(RawTweet.author_name), recent)
                      .group_by(RawTweet.handle)).all()
    return [(h, n or "", c or 0) for h, n, c in rows]


def resolve_handle(query: str, limit: int = 6) -> list[str]:
    """Turn a loosely typed name into archived handles, best first.

    Case, '@', underscores and punctuation are ignored, the display name counts as well as the
    handle ('semianalysis', 'semi', 'Semi Analysis' all find @SemiAnalysis_), and near-misses
    are caught by fuzzy matching ('semianalisys'). An exact match returns just that handle.
    """
    import difflib

    q = _norm(query)
    if not q:
        return []
    accounts = _known_accounts()
    by_activity = sorted(accounts, key=lambda a: a[2], reverse=True)
    exact = [h for h, n, _ in by_activity if _norm(h) == q]
    if exact:
        return exact[:1]
    partial = [h for h, n, _ in by_activity if q in _norm(h) or (n and q in _norm(n))]
    if partial:
        return partial[:limit]
    keys: dict[str, str] = {}
    for h, n, _ in by_activity:
        keys.setdefault(_norm(h), h)
        if n:
            keys.setdefault(_norm(n), h)
    # Typo tolerance: keep only candidates nearly as close as the best one, so 'damodoran' finds
    # AswathDamodaran without dragging in every handle that merely starts with 'dam'.
    def closeness(k: str) -> float:
        # Best match of q against any same-length stretch of k, so a typo of *part* of a long
        # name ('damodoran' inside 'aswathdamodaran') scores as well as a typo of the whole.
        if len(k) <= len(q):
            return difflib.SequenceMatcher(None, q, k).ratio()
        return max(difflib.SequenceMatcher(None, q, k[i:i + len(q)]).ratio()
                   for i in range(len(k) - len(q) + 1))

    scored = sorted(((closeness(k), k) for k in keys), reverse=True)
    scored = [(r, k) for r, k in scored if r >= 0.75]
    out: list[str] = []
    for r, k in scored:
        if r < scored[0][0] - 0.08:
            break
        if keys[k] not in out:
            out.append(keys[k])
    return out[:limit]


def suggested_accounts(limit: int = 8) -> list[str]:
    """Accounts worth a tap from a bare /who: VIPs, then ones you've voted on, then the busiest."""
    from agents.priority import load_important

    out: list[str] = []
    accounts = _known_accounts()
    canon = {h.lower(): h for h, _, _ in accounts}
    for h in load_important():
        if h in canon:
            out.append(canon[h])
    with get_session() as s:
        voted = s.exec(select(PickFeedback.handle, func.count(PickFeedback.id))
                       .group_by(PickFeedback.handle)
                       .order_by(func.count(PickFeedback.id).desc())).all()
    out += [canon[h.lower()] for h, _ in voted if h and h.lower() in canon]
    out += [h for h, _, _ in sorted(accounts, key=lambda a: a[2], reverse=True)]
    seen, picked = set(), []
    for h in out:
        if h.lower() not in seen:
            seen.add(h.lower())
            picked.append(h)
    return picked[:limit]


def _who_buttons(handles: list[str]) -> dict:
    rows = [[{"text": f"@{h}", "callback_data": f"who:{h}"[:64]} for h in handles[i:i + 2]]
            for i in range(0, len(handles), 2)]
    return {"inline_keyboard": rows}


def _handle_from_reply(msg: dict) -> str | None:
    """The tweet author of a bot message the user replied to (picks link to x.com/<handle>/status)."""
    import re

    rep = msg.get("reply_to_message") or {}
    for ent in rep.get("entities") or []:
        m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/", ent.get("url") or "")
        if m:
            return m.group(1)
    return None


def who(handle: str, days: int = 30) -> dict | None:
    handle = handle.lstrip("@").strip()
    if not handle:
        return None
    since = utcnow() - timedelta(days=days)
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


def cmd_who(token: str, chat_id: str, arg: str, msg: dict | None = None) -> None:
    query = arg.strip() or (_handle_from_reply(msg) if msg else None) or ""
    if not query:
        picks = suggested_accounts()
        telegram.send_message(token, chat_id,
                              "Which account? Tap one, type part of a name (/who semi), or reply "
                              "to a pick with /who.", reply_markup=_who_buttons(picks) if picks else None)
        return
    matches = resolve_handle(query)
    if not matches:
        telegram.send_message(token, chat_id, f"No saved account looks like <b>{_esc(query)}</b>.")
        return
    if len(matches) > 1:
        telegram.send_message(token, chat_id, f"Several accounts match <b>{_esc(query)}</b>:",
                              reply_markup=_who_buttons(matches))
        return
    _send_who(token, chat_id, matches[0])


def _send_who(token: str, chat_id: str, handle: str) -> None:
    info = who(handle)
    if info is None:
        telegram.send_message(token, chat_id, f"No saved tweets from @{_esc(handle)}.")
        return
    tz = _tz()
    rating = f"👍 {info['up']} · 👎 {info['down']}"
    if info["bias"]:
        rating += f" → radar nudges its tweets {info['bias']:+.1f}"
    header = (f"👤 <b>@{_esc(info['handle'])}</b>\n"
              f"{info['count']} tweets saved in the last {info['days']} days · your votes: {rating}")
    blocks = [_line(r.handle, r.text, r.url, _when(r.created_at, tz)) for r in info["recent"]]
    _send_long(token, chat_id, header, blocks)


BUTTON_PREFIXES = ("who:", "exc:", "vip:")


def handle_button(token: str, chat_id: str, cq: dict) -> None:
    """Non-vote inline buttons: the /who chooser ('who:'), and the accounts report's
    exclude-from-scraping ('exc:') and make-VIP ('vip:') actions."""
    from agents.priority import exclude_account, mark_important

    msg = cq.get("message") or {}
    data = cq.get("data") or ""
    kind, _, handle = data.partition(":")
    if str((msg.get("chat") or {}).get("id")) != str(chat_id) or f"{kind}:" not in BUTTON_PREFIXES:
        telegram.answer_callback(token, cq["id"], "")
        return
    if kind == "who":
        telegram.answer_callback(token, cq["id"], "")
        _send_who(token, chat_id, handle)
    elif kind == "exc":
        exclude_account(handle, note="from the accounts report")
        telegram.answer_callback(token, cq["id"], f"🚫 @{handle} won't be scraped anymore")
        logger.info("Excluded @%s via Telegram", handle)
    elif kind == "vip":
        mark_important(handle)
        telegram.answer_callback(token, cq["id"], f"⭐ @{handle} is now a VIP")
        logger.info("Marked @%s VIP via Telegram", handle)


_ask_lock = threading.Lock()


def _md_to_html(md: str) -> str:
    """The model writes light Markdown; Telegram's HTML mode needs tags (and escaping)."""
    import re as _re

    out = _esc(md)
    out = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = _re.sub(r"(?m)^\s*[*-]\s+", "• ", out)
    out = _re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<i>\1</i>", out)
    return out


def _format_answer(res: dict, question: str) -> str:
    text = (f"💬 <b>{_esc(question)}</b>\n<i>from your saved tweets (last {res['days']} day(s)) "
            "and your bookmarks 🔖</i>\n\n")
    text += _md_to_html(res["answer"])
    if res["sources"]:
        hits = res.get("hits") or res["sources"]
        lines = []
        for r in res["sources"][:8]:
            n = hits.index(r) + 1 if r in hits else "?"
            who = f'<a href="{_esc(r.url)}">@{_esc(r.handle)}</a>' if r.url else f"@{_esc(r.handle)}"
            lines.append(f"[{n}] {who}" + (" 🔖" if getattr(r, "bookmark", False) else ""))
        text += "\n\n<b>Sources</b>\n" + "\n".join(lines)
    return text


def cmd_ask(token: str, chat_id: str, arg: str) -> None:
    """Answer from the archive in a worker thread, so presses and other commands keep flowing
    while the local model thinks (~10-60s)."""
    question = arg.strip()
    if not question:
        telegram.send_message(token, chat_id, "Usage: /ask what did people say about the Fed this week\n"
                              "(add 'today' or 'this month', or start with e.g. 3d, to set the range)")
        return
    if not _ask_lock.acquire(blocking=False):
        telegram.send_message(token, chat_id, "Still working on the previous question — one at a time.")
        return
    telegram.send_message(token, chat_id, "🔎 Reading your saved tweets…", silent=True)

    def work():
        try:
            from agents import ask
            res = ask.answer(question)
            _send_long(token, chat_id, _format_answer(res, question), [])
        except Exception as e:
            logger.exception("/ask failed")
            telegram.send_message(token, chat_id, f"Sorry, that failed: {_esc(str(e))[:200]}")
        finally:
            _ask_lock.release()
    threading.Thread(target=work, name="bot-ask", daemon=True).start()


def cmd_bookmarks(token: str, chat_id: str, arg: str) -> None:
    """One more (or n more) from the bookmark pile, now. Doesn't check X for new bookmarks; opens
    the post pages only if no collect is running. The model takes a while, so it runs off-thread."""
    from agents import bookmarks

    n, kind = 1, None
    for tok in arg.lower().split():
        if tok.isdigit():
            n = int(tok)
        elif tok in bookmarks.KIND_ALIASES:
            kind = bookmarks.KIND_ALIASES[tok]
        else:
            telegram.send_message(token, chat_id, "Usage: /bookmarks [read|try|ref|quick] [number]")
            return
    n = max(1, min(n, 5))
    telegram.send_message(token, chat_id, "🔖 Getting your next bookmark…", silent=True)

    def work():
        try:
            res = bookmarks.run_drip(count=n, refresh=False, lock_wait=0, morning=False, kind=kind)
            if not res["sent"]:
                telegram.send_message(token, chat_id, f"Nothing sent: {_esc(res['reason'] or 'no bookmarks waiting')}.")
        except Exception as e:
            logger.exception("/bookmarks failed")
            telegram.send_message(token, chat_id, f"Sorry, that failed: {_esc(str(e))[:200]}")
    threading.Thread(target=work, name="bot-bookmarks", daemon=True).start()


def cmd_accounts(token: str, chat_id: str, arg: str) -> None:
    from agents import accounts_report
    for text, kb in accounts_report.messages(accounts_report.build()):
        telegram.send_message(token, chat_id, text, reply_markup=kb, silent=kb is not None)


COMMANDS = {"more": cmd_more, "accounts": cmd_accounts, "bookmarks": cmd_bookmarks, "ask": cmd_ask, "search": cmd_search, "who": cmd_who,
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
    if fn is cmd_who:
        cmd_who(token, chat_id, arg, msg)
    else:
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
            cq = u.get("callback_query")
            if cq and (cq.get("data") or "").startswith("bm:"):
                from agents import bookmarks
                bookmarks.handle_press(token, chat_id, cq)
            elif cq and (cq.get("data") or "").startswith(BUTTON_PREFIXES):
                handle_button(token, chat_id, cq)
            elif cq:
                feedback.handle_press(token, chat_id, cq)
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
         {"command": "ask", "description": "Ask a question, answered from your saved tweets"},
         {"command": "accounts", "description": "Who earns their place in your feed"},
         {"command": "bookmarks", "description": "The next bookmark from your pile, with a TL;DR"},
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
