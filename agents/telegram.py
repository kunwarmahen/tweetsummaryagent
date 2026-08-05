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


def format_messages(themes: list[dict], date_str: str, total_tweets: int,
                    important: dict[str, str] | None = None, radar: bool = False) -> list[str]:
    """Render themes into one or more Telegram-HTML message strings.

    Each theme dict has: title, summary, tweets (list of TweetItem). Important accounts
    (handle_lowercased keys in `important`) are marked with ⭐ since Telegram has no color.
    In radar mode each entry is a single pick: the summary is a punchy why-it-matters line
    shown above the linked tweet, rather than a theme title over a bullet list.
    """
    important = important or {}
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


def send_message(token: str, chat_id: str, text: str) -> bool:
    url = API.format(token=token, method="sendMessage")
    payload = json.dumps({
        "chat_id": chat_id, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": True,
    }).encode()
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        logger.error("Telegram send failed: %s %s", e.code, e.read().decode(errors="ignore")[:200])
        return False
    except Exception as e:
        logger.error("Telegram send failed: %s", e)
        return False


def send_digest(token: str, chat_id: str, themes: list[dict], date_str: str, total_tweets: int,
                important: dict[str, str] | None = None, radar: bool = False) -> bool:
    messages = format_messages(themes, date_str, total_tweets, important, radar=radar)
    ok = True
    for msg in messages:
        if not send_message(token, chat_id, msg):
            ok = False
    return ok


def get_updates(token: str) -> list[dict]:
    """Fetch recent updates — used to discover the chat id during setup."""
    url = API.format(token=token, method="getUpdates")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read()).get("result", [])
    except Exception as e:
        logger.error("getUpdates failed: %s", e)
        return []
