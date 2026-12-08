"""Telegram delivery — send the digest to a chat via the Bot API.

Telegram caps messages at 4096 chars and supports only a small HTML subset (no CSS), so
we format a compact themed message and split it across messages as needed. Uses stdlib
urllib (no extra dependency).
"""
from __future__ import annotations

import html
import json
import logging
import urllib.error
import urllib.request

logger = logging.getLogger("telegram")

API = "https://api.telegram.org/bot{token}/{method}"
_MAX_LEN = 3800   # stay safely under Telegram's 4096 limit


def _esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def _header(themes: list[dict], date_str: str, total_tweets: int,
            important: dict[str, str], radar: bool) -> str:
    unit = "picks" if radar else "themes"
    header = (f"📡 <b>Your Radar</b> — {_esc(date_str)}" if radar
              else f"📰 <b>Daily X Digest</b> — {_esc(date_str)}")
    header += f"\n{total_tweets} tweets · {len(themes)} {unit}"
    # Legend line of important accounts actually present.
    present = []
    for th in themes:
        for t in th["tweets"]:
            if t.handle.lower() in important and t.handle not in present:
                present.append(t.handle)
    if present:
        header += "\n⭐ Important: " + ", ".join(f"@{_esc(h)}" for h in present)
    return header


def format_messages(themes: list[dict], date_str: str, total_tweets: int,
                    important: dict[str, str] | None = None, radar: bool = False) -> list[str]:
    """Render themes into one or more Telegram-HTML message strings.

    Each theme dict has: title, summary, tweets (list of TweetItem). Important accounts
    (handle_lowercased keys in `important`) are marked with ⭐ since Telegram has no color.
    In radar mode each entry is a single pick: the summary is a punchy why-it-matters line
    shown above the linked tweet, rather than a theme title over a bullet list.
    """
    important = important or {}
    header = _header(themes, date_str, total_tweets, important, radar)
    if not themes:
        return [header + "\n\n<i>No new tweets in the selected window.</i>"]

    blocks: list[str] = []
    for th in themes:
        if radar:
            t = th["tweets"][0]
            handle = _esc(t.handle)
            star = "⭐ " if t.handle.lower() in important else ""
            link = f'<a href="{_esc(t.url)}">@{handle}</a>' if t.url else f"@{handle}"
            from agents.util import tidy_tweet_text
            snippet = _esc(tidy_tweet_text(t.text or "").replace("\n", " ")[:200])
            blocks.append(f"\n💡 <b>{_esc(th['summary'])}</b>\n{star}{link}: {snippet}")
            continue
        lines = [f"\n<b>{_esc(th['title'])}</b>", _esc(th["summary"])]
        for t in th["tweets"][:5]:
            handle = _esc(t.handle)
            star = "⭐ " if t.handle.lower() in important else ""
            link = f'<a href="{_esc(t.url)}">@{handle}</a>' if t.url else f"@{handle}"
            lines.append(f"• {star}{link}")
        blocks.append("\n".join(lines))

    # Pack blocks into messages under the length limit.
    messages: list[str] = []
    current = header
    for block in blocks:
        if len(current) + len(block) + 2 > _MAX_LEN:
            messages.append(current)
            current = block.lstrip("\n")
        else:
            current += "\n" + block
    if current:
        messages.append(current)
    return messages


def _call(token: str, method: str, payload: dict, timeout: int = 30) -> dict | None:
    """POST a Bot API method; returns the decoded `result` (or None on any failure)."""
    url = API.format(token=token, method=method)
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read() or b"{}")
            return body.get("result", {}) if body.get("ok", True) else None
    except urllib.error.HTTPError as e:
        logger.error("Telegram %s failed: %s %s", method, e.code,
                     e.read().decode(errors="ignore")[:200])
    except Exception as e:
        logger.error("Telegram %s failed: %s", method, e)
    return None


def send_message(token: str, chat_id: str, text: str, reply_markup: dict | None = None,
                 silent: bool = False) -> bool:
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True, "disable_notification": silent}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _call(token, "sendMessage", payload) is not None


def send_digest(token: str, chat_id: str, themes: list[dict], date_str: str, total_tweets: int,
                important: dict[str, str] | None = None, radar: bool = False) -> bool:
    if radar:
        return send_radar(token, chat_id, themes, date_str, total_tweets, important)
    messages = format_messages(themes, date_str, total_tweets, important, radar=radar)
    ok = True
    for msg in messages:
        if not send_message(token, chat_id, msg):
            ok = False
    return ok


# ---------------------------------------------------------------- radar + 👍/👎 feedback
def feedback_keyboard(tweet_id: str, current: int = 0) -> dict:
    """Inline 👍/👎 buttons for one pick; the chosen side is marked ✅ (pressing again re-votes)."""
    up = "✅ 👍" if current > 0 else "👍"
    down = "✅ 👎" if current < 0 else "👎"
    return {"inline_keyboard": [[
        {"text": up, "callback_data": f"fb:+:{tweet_id}"},
        {"text": down, "callback_data": f"fb:-:{tweet_id}"},
    ]]}


def format_radar_pick(theme: dict, important: dict[str, str] | None = None) -> str:
    from agents.util import tidy_tweet_text

    important = important or {}
    t = theme["tweets"][0]
    handle = _esc(t.handle)
    star = "⭐ " if t.handle.lower() in important else ""
    link = f'<a href="{_esc(t.url)}">@{handle}</a>' if t.url else f"@{handle}"
    snippet = _esc(tidy_tweet_text(t.text or "").replace("\n", " ")[:300])
    out = f"💡 <b>{_esc(theme['summary'])}</b>\n{star}{link}: {snippet}"
    if theme.get("follows"):
        out = f"↺ <i>Follow-up to: {_esc(theme['follows'][:120])}</i>\n" + out
    if (theme.get("boost") or 0) >= 0.3:
        out += "\n<i>↑ ranked higher from your votes</i>"
    if getattr(t, "quote_text", None):
        qa = f"@{_esc(t.quote_author)}: " if getattr(t, "quote_author", None) else ""
        out += f"\n↪ <i>{qa}{_esc(tidy_tweet_text(t.quote_text).replace(chr(10), ' ')[:200])}</i>"
    if getattr(t, "card", None):
        out += f"\n🔗 {_esc(t.card[:140])}"
    return out


def send_radar(token: str, chat_id: str, themes: list[dict], date_str: str, total_tweets: int,
               important: dict[str, str] | None = None) -> bool:
    """Radar delivery: a header, then one message per pick carrying its own 👍/👎 buttons.

    Only the header notifies; picks are sent silently so the phone buzzes once, not nine times.
    """
    header = _header(themes, date_str, total_tweets, important or {}, radar=True)
    if themes:
        header += "\n<i>Tap 👍/👎 on picks to teach the radar your taste.</i>"
    else:
        header += "\n\n<i>Nothing cleared the bar today.</i>"
    ok = send_message(token, chat_id, header)
    for th in themes:
        if not th.get("tweets"):
            continue
        tid = th["tweets"][0].tweet_id
        if not send_message(token, chat_id, format_radar_pick(th, important),
                            reply_markup=feedback_keyboard(tid), silent=True):
            ok = False
    return ok


def answer_callback(token: str, callback_id: str, text: str) -> None:
    """Acknowledge a button press (stops the client spinner; shows a brief toast)."""
    _call(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def edit_reply_markup(token: str, chat_id: str, message_id: int, markup: dict) -> None:
    _call(token, "editMessageReplyMarkup",
          {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup})


def poll_updates(token: str, offset: int | None = None, timeout: int = 0) -> list[dict] | None:
    """getUpdates; None on failure (so a caller's loop can back off instead of spinning).

    `timeout` > 0 long-polls: Telegram holds the request open until an update arrives or the
    timeout passes, so presses and commands are handled within about a second.
    """
    payload: dict = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset:
        payload["offset"] = offset
    result = _call(token, "getUpdates", payload, timeout=timeout + 15)
    return result if isinstance(result, list) else None


def get_updates(token: str, offset: int | None = None) -> list[dict]:
    """Fetch pending updates now (chat-id discovery during setup)."""
    return poll_updates(token, offset) or []
