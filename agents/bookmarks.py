"""Bookmark drip: a few of your X bookmarks each morning, so the pile actually gets read.

    scrape        read x.com/i/bookmarks (History -> Bookmarks); stops at bookmarks it already has
    expand        open a bookmark's own page for the whole thread and the full text of long posts
    score_pending rank the pile once: "still worth reading today?" 0-10 (local model, your topics
                  and votes); old low scorers are archived, so the drip serves the best first
    choose        today's picks: your newest unseen bookmark, then the best-ranked ones waiting
    write_tldr    one local-model call per pick: what it says and the takeaway
    run_drip      the morning job (and /bookmarks): scrape + expand under the run lock, then send
    handle_press  the ✅ Read / ⏰ Later / 🗑 Drop buttons (and undo)

Nothing is changed on X: read / dropped / snoozed state lives only in the `bookmarks` table.
"""
from __future__ import annotations

import html
import logging
import random
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlmodel import func, select

from db.models import Bookmark
from db.session import get_session, get_settings
from timeutil import utcnow

logger = logging.getLogger("bookmarks")

BOOKMARKS_URL = "https://x.com/i/bookmarks"   # redirects to /i/history (Bookmarks tab) since Dec 2026
_MAX_ROUNDS = 500         # scroll rounds on a first import (~3-7 posts each; 1,000 took ~250)
_IDLE_ROUNDS = 3          # rounds that add nothing = the end of the list
_KNOWN_STOP = 5           # this many already-saved bookmarks seen = caught up (newest-first list)
_THREAD_ROUNDS = 6        # scrolls down a post page while the author's thread continues
_SNOOZE_DAYS = 3          # ⏰ Later
_IGNORED_DAYS = 2         # sent but never tapped
_MAX_SNOOZES = 3          # the 3rd ⏰ Later archives it
_SHOWN_GRACE_HOURS = 20   # a pick still untapped after this counts as ignored
_THREAD_CHARS = 6000      # thread text given to the model
_WPM = 230
_SHORT_WORDS = 60         # a lone post shorter than this is shown whole, no TL;DR needed
_SCORE_BATCH = 20
_PRUNE_BELOW = 4.0        # ranked under this and older than _PRUNE_AGE_DAYS: archived, not dripped
_PRUNE_AGE_DAYS = 30

WAITING = ("new", "later", "shown")
_DONE_LABEL = {"read": "✅ Read", "dropped": "🗑 Dropped", "later": "⏰ Snoozed",
               "archived": "📦 Archived (snoozed 3×)"}

_drip_lock = threading.Lock()   # one drip at a time (morning job vs /bookmarks)


# ---------------------------------------------------------------- helpers
def _esc(s: str | None) -> str:
    return html.escape(s or "", quote=False)


def _collector():
    """A Collector just for its extraction helpers (_to_item, _apply_expansion)."""
    from agents.base import AgentContext
    from agents.collector import Collector
    from config import settings

    return Collector(AgentContext(config=settings, logger=logger,
                                  app_settings=SimpleNamespace(max_tweets_per_account=50)))


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _row_from(t) -> Bookmark:
    return Bookmark(tweet_id=t.tweet_id, handle=t.handle, author_name=t.author_name, text=t.text or "",
                    url=t.url, posted_at=_parse_iso(t.created_at), quote_text=t.quote_text,
                    quote_author=t.quote_author, links=" ".join(t.links or []) or None,
                    card=t.card, truncated=t.truncated)


def _item(b: Bookmark):
    from state import TweetItem

    return TweetItem(tweet_id=b.tweet_id, handle=b.handle, text=b.text, url=b.url,
                     author_name=b.author_name, truncated=b.truncated)


def _aware(dt: datetime | None) -> datetime | None:
    from datetime import timezone

    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


_WINDOWS = (4096, 8192, 16384, 32768)


def _window(text: str, reply_tokens: int = 1024) -> int:
    """num_ctx for system + prompt + reply. Saved posts run ~2 chars/token (links, emoji,
    non-English), not the ~4 the summarizer assumes, and Ollama silently drops what doesn't fit."""
    need = len(text) // 2 + reply_tokens
    return next((w for w in _WINDOWS if need <= w), _WINDOWS[-1])


def _chat_json(model: str, system: str, prompt: str, temperature: float = 0.2):
    import ollama

    from agents.util import extract_json
    from config import settings

    client = ollama.Client(host=settings.ollama_url)
    num_ctx = _window(system + prompt)
    for _ in range(2):
        resp = client.chat(
            model=model, format="json", options={"temperature": temperature, "num_ctx": num_ctx},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}])
        # 'length' = the window filled up mid-reply: retry once with room to spare
        if resp.get("done_reason") != "length" or num_ctx >= _WINDOWS[-1]:
            break
        num_ctx = _WINDOWS[min(_WINDOWS.index(num_ctx) + 1, len(_WINDOWS) - 1)]
        logger.info("Model reply cut off; retrying with num_ctx=%d", num_ctx)
    try:
        return extract_json(resp["message"]["content"])
    except ValueError:
        return None


def _save(b: Bookmark) -> None:
    # merge, not add: the caller's (detached) object stays readable after the commit
    with get_session() as s:
        s.merge(b)
        s.commit()


def waiting_count() -> int:
    with get_session() as s:
        return s.exec(select(func.count(Bookmark.id)).where(Bookmark.state.in_(WAITING))).one()


# ---------------------------------------------------------------- scraping (Playwright, sync)
def _selected_tab(page) -> str | None:
    return page.evaluate("""() => { const t = document.querySelector('[role="tab"][aria-selected="true"]');
                                    return t ? t.innerText.trim() : null; }""")


def scrape(page, known: set[str]) -> list:
    """Bookmarks not in `known`, newest first. Raises if logged out or on the wrong tab."""
    from agents import selectors
    from agents.collector import _EXTRACT_JS

    c = _collector()
    page.goto(BOOKMARKS_URL, wait_until="domcontentloaded", timeout=30_000)
    try:
        page.wait_for_selector(selectors.TWEET, timeout=15_000)
    except Exception:
        if page.query_selector(selectors.PROFILE_LINK) is None:
            raise RuntimeError("X session is not active (logged out); can't read bookmarks")
        logger.info("No posts on the bookmarks page")
        return []
    page.wait_for_timeout(1500)
    tab = _selected_tab(page)
    # History has Bookmarks and Likes tabs: never import likes by mistake.
    if tab is not None and not tab.lower().startswith("bookmark"):
        raise RuntimeError(f"X's bookmarks page opened on the {tab!r} tab; not importing")

    seen: dict = {}
    idle = known_hits = 0
    stop = "scroll cap"
    for _ in range(_MAX_ROUNDS):
        grew = False
        for raw in page.evaluate(_EXTRACT_JS):
            item = c._to_item(raw, fallback_handle="")
            if item is None or item.tweet_id in seen:
                continue
            seen[item.tweet_id] = item
            grew = True
            known_hits += item.tweet_id in known
        if known_hits >= _KNOWN_STOP:
            stop = "caught up"
            break
        idle = 0 if grew else idle + 1
        if idle >= _IDLE_ROUNDS:
            stop = "end of list"
            break
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(1200 + random.randint(0, 600) + (1500 if not grew else 0))
    new = [t for t in seen.values() if t.tweet_id not in known]
    logger.info("Bookmarks page: %d seen, %d new (stopped: %s)", len(seen), len(new), stop)
    return new


def save_new(items: list) -> int:
    """Insert bookmarks oldest first, so a higher id means a more recent bookmark."""
    with get_session() as s:
        have = set(s.exec(select(Bookmark.tweet_id)).all())
        n = 0
        for t in reversed(items):
            if t.tweet_id not in have:
                s.add(_row_from(t))
                have.add(t.tweet_id)
                n += 1
        s.commit()
    return n


def _thread_rows(page, root_id: str, root_handle: str) -> list[dict]:
    """The post page's rows, scrolling while the author's thread continues below the focal post."""
    from agents.collector import _EXTRACT_JS

    c = _collector()
    merged: dict[str, dict] = {}
    for _ in range(_THREAD_ROUNDS):
        grew = False
        for raw in page.evaluate(_EXTRACT_JS):
            if raw.get("url") and raw["url"] not in merged:
                merged[raw["url"]] = raw
                grew = True
        rows = list(merged.values())
        items = [c._to_item(r, fallback_handle=root_handle) for r in rows]
        idx = next((i for i, t in enumerate(items) if t and t.tweet_id == root_id), None)
        ended = idx is not None and any(t and t.handle.lower() != root_handle.lower()
                                        for t in items[idx + 1:])
        if not grew or ended:
            break
        page.mouse.wheel(0, 3000)
        page.wait_for_timeout(1200 + random.randint(0, 500))
    return list(merged.values())


def expand(page, b: Bookmark) -> None:
    """Open the bookmark's own page: full text of a cut-off post, plus the author's thread."""
    from agents import selectors

    page.goto(b.url, wait_until="domcontentloaded", timeout=30_000)
    page.wait_for_selector(selectors.TWEET, timeout=15_000)
    page.wait_for_timeout(1500)
    rows = _thread_rows(page, b.tweet_id, b.handle)
    root = _item(b)
    st = SimpleNamespace(raw_tweets=[root])
    _collector()._apply_expansion(root, rows, {root.tweet_id: root}, st)
    parts = st.raw_tweets[1:]
    b.text, b.truncated = root.text, root.truncated
    b.thread_text = "\n\n".join(p.text for p in parts if p.text)
    b.thread_parts = 1 + len(parts)
    b.expanded = True


# ---------------------------------------------------------------- choosing
def choose(n: int, now: datetime | None = None) -> list[Bookmark]:
    """Today's picks. Untapped picks from earlier go back in the queue first.

    With room for two or more, the first is your newest unseen bookmark (it's what you're into
    right now); the rest are the best-ranked waiting ones (snoozed ones once due), newest first
    among equals and among the not-yet-ranked.
    """
    now = now or utcnow()
    with get_session() as s:
        stale = s.exec(select(Bookmark).where(Bookmark.state == "shown",
                                              Bookmark.shown_at < now - timedelta(hours=_SHOWN_GRACE_HOURS))).all()
        for b in stale:
            b.state, b.due_at = "later", now + timedelta(days=_IGNORED_DAYS)
            s.add(b)
        s.commit()

        picks: list[Bookmark] = []
        if n >= 2:
            newest = s.exec(select(Bookmark).where(Bookmark.state == "new")
                            .order_by(Bookmark.id.desc())).first()
            if newest:
                picks.append(newest)
        due = (Bookmark.state == "new") | ((Bookmark.state == "later") & (Bookmark.due_at <= now))
        q = select(Bookmark).where(due)
        if picks:
            q = q.where(Bookmark.id != picks[0].id)
        q = q.order_by(Bookmark.worth.is_(None), Bookmark.worth.desc(), Bookmark.id.desc())
        picks += s.exec(q.limit(n - len(picks))).all()
    return picks


# ---------------------------------------------------------------- ranking the pile
_WORTH_SYSTEM = (
    "You help a reader work through posts they bookmarked on X to read later. The reader cares "
    "about: {interest}. Score each saved post 0-10 on: is it still worth their time TODAY? "
    "High: durable insight, deep explainers, tutorials, research, tools worth trying, sharp "
    "analysis that hasn't gone stale. Low: news whose moment has passed (mind the post's age), "
    "memes, jokes, hype, giveaways, generic motivation, promo, posts with almost no text. "
    "Be decisive and use the whole range. Respond ONLY with JSON."
)


def _age_label(b: Bookmark, now: datetime) -> str:
    posted = _aware(b.posted_at)
    if posted is None:
        return "age unknown"
    days = max(0, (now - posted).days)
    return f"posted {days} days ago" if days < 60 else f"posted {days // 30} months ago"


def _brief(b: Bookmark) -> str:
    out = (b.text or "").replace("\n", " ")
    if b.thread_text:
        out += " " + b.thread_text.replace("\n", " ")
    if b.quote_text:
        out += f" [quoting @{b.quote_author or '?'}: {b.quote_text.replace(chr(10), ' ')}]"
    if b.card:
        out += f" [link: {b.card}]"
    return out[:500]


def score_pending(model: str, now: datetime | None = None) -> tuple[int, int]:
    """Rank waiting bookmarks that have no score yet. Returns (scored, archived).

    A batch the model garbles stays unscored and is retried next run (unscored ones still get
    dripped, after the ranked ones). Recent saves are never archived, however they score.
    """
    from agents import feedback
    from db.models import Topic

    now = now or utcnow()
    with get_session() as s:
        rows = list(s.exec(select(Bookmark).where(Bookmark.state.in_(WAITING), Bookmark.worth.is_(None))
                           .order_by(Bookmark.id.desc())).all())
        topics = [t.name for t in s.exec(select(Topic)).all()]
    if not rows:
        return 0, 0
    profile = feedback.load_profile()
    system = _WORTH_SYSTEM.format(interest=", ".join(topics) or "technology, AI, markets and business")
    system += profile.prompt_block()
    scored = archived = 0
    logger.info("Ranking %d bookmarks with %s", len(rows), model)
    for start in range(0, len(rows), _SCORE_BATCH):
        batch = rows[start:start + _SCORE_BATCH]
        lines = [f"[{i}] ({_age_label(b, now)}) @{b.handle}: {_brief(b)}" for i, b in enumerate(batch)]
        prompt = ("Rate each saved post.\n\n" + "\n".join(lines) +
                  '\n\nRespond: {"scores":[{"i":0,"s":7}, ...]} with one entry per index shown.')
        try:
            data = _chat_json(model, system, prompt)
        except Exception:
            logger.exception("Ranking batch failed; retrying next run")
            continue
        by_idx = {}
        for e in (data.get("scores", []) if isinstance(data, dict) else []):
            if isinstance(e, dict):
                try:
                    by_idx[int(e.get("i"))] = float(e.get("s"))
                except (TypeError, ValueError):
                    pass
        for i, b in enumerate(batch):
            if i not in by_idx:
                continue
            b.worth = max(0.0, min(10.0, profile.adjust(b.handle, by_idx[i])))
            posted = _aware(b.posted_at)
            if (b.state == "new" and b.worth < _PRUNE_BELOW and posted is not None
                    and posted < now - timedelta(days=_PRUNE_AGE_DAYS)):
                b.state, b.done_at = "archived", now
                archived += 1
            _save(b)
            scored += 1
        logger.info("Ranked %d/%d bookmarks", min(start + _SCORE_BATCH, len(rows)), len(rows))
    return scored, archived


# ---------------------------------------------------------------- reading aids
def _words(b: Bookmark) -> int:
    return len(f"{b.text} {b.thread_text}".split())


def read_minutes(b: Bookmark) -> int:
    return max(1, round(_words(b) / _WPM))


def needs_tldr(b: Bookmark) -> bool:
    return b.thread_parts > 1 or bool(b.links) or bool(b.quote_text) or _words(b) >= _SHORT_WORDS


def _source_text(b: Bookmark) -> str:
    out = f"@{b.handle} wrote:\n{b.text}"
    if b.thread_text:
        out += f"\n\n{b.thread_text}"
    if b.quote_text:
        out += f"\n\n[quoting @{b.quote_author or '?'}: {b.quote_text}]"
    if b.link_title:
        out += f"\n\n[linked article ({b.link_site}): {b.link_title}]"
    elif b.card:
        out += f"\n\n[link: {b.card}]"
    return out[:_THREAD_CHARS]


_TLDR_SYSTEM = (
    "You help a busy reader recall a post they saved to read later. Write a TL;DR of at most two "
    "short sentences: the main idea with the concrete specifics the post gives (names, numbers, "
    "claims), then the takeaway. Plain words, no hype, don't open with 'This thread' or 'The "
    "author'. Never add facts that aren't in the text. Respond only with JSON: {\"tldr\": \"...\"}"
)


def write_tldr(b: Bookmark, model: str) -> str | None:
    for _ in range(2):      # the small model occasionally returns nothing usable
        data = _chat_json(model, _TLDR_SYSTEM, _source_text(b))
        tldr = str(data.get("tldr", "")).strip() if isinstance(data, dict) else ""
        if tldr:
            return tldr
    return None


def enrich(b: Bookmark, model: str) -> None:
    """Linked-article title, then the TL;DR. Failures just leave the fields empty."""
    if b.links and b.link_title is None:
        from agents.articles import summarize_link

        info = summarize_link(b.links.split()[0])
        b.link_title, b.link_site = (info["title"], info["site"]) if info else ("", "")
    if not b.tldr and needs_tldr(b):
        try:
            b.tldr = write_tldr(b, model)
        except Exception:
            logger.exception("TL;DR failed for %s", b.tweet_id)


# ---------------------------------------------------------------- Telegram
def format_pick(b: Bookmark) -> str:
    from agents.util import tidy_tweet_text

    who = f'<a href="{_esc(b.url)}">@{_esc(b.handle)}</a>' if b.url else f"@{_esc(b.handle)}"
    meta = []
    if b.thread_parts > 1:
        meta.append(f"🧵 {b.thread_parts} posts")
    meta.append(f"~{read_minutes(b)} min" + (" + article" if b.link_title else ""))
    if b.posted_at:
        meta.append(f"posted {b.posted_at.strftime('%b %d')}")
    text = tidy_tweet_text(b.text).replace("\n", " ")
    cap = 280 if b.tldr else 500
    snippet = text[:cap] + "…" if len(text) > cap else text
    out = (f"🔖 <b>{_esc(b.tldr)}</b>\n" if b.tldr else "🔖 ") + f"{who} · {' · '.join(meta)}\n{_esc(snippet)}"
    if b.quote_text:
        qa = f"@{_esc(b.quote_author)}: " if b.quote_author else ""
        out += f"\n↪ <i>{qa}{_esc(tidy_tweet_text(b.quote_text).replace(chr(10), ' ')[:200])}</i>"
    if b.link_title and b.link_title[:60].lower() not in text.lower():
        out += f"\n🔗 {_esc(b.link_title[:140])} — {_esc(b.link_site)}"
    elif b.card and not b.link_title and b.card[:60].lower() not in text.lower():
        out += f"\n🔗 {_esc(b.card[:140])}"
    return out


def keyboard(tweet_id: str, url: str | None, state: str | None = None) -> dict:
    """Open ↗ plus Read / Later / Drop; once one is tapped, a single status button that undoes it."""
    rows = [[{"text": "Open ↗", "url": url}]] if url else []
    if state in _DONE_LABEL:
        rows.append([{"text": f"{_DONE_LABEL[state]} · tap to undo", "callback_data": f"bm:u:{tweet_id}"}])
    else:
        rows.append([{"text": "✅ Read", "callback_data": f"bm:r:{tweet_id}"},
                     {"text": "⏰ Later", "callback_data": f"bm:l:{tweet_id}"},
                     {"text": "🗑 Drop", "callback_data": f"bm:d:{tweet_id}"}])
    return {"inline_keyboard": rows}


def apply_action(action: str, tweet_id: str, now: datetime | None = None) -> Bookmark | None:
    """r = read, d = dropped, l = snooze (the 3rd archives it), u = undo back to 'shown'."""
    now = now or utcnow()
    with get_session() as s:
        b = s.exec(select(Bookmark).where(Bookmark.tweet_id == tweet_id)).first()
        if b is None or action not in ("r", "d", "l", "u"):
            return None
        if action == "u":
            if b.state in ("later", "archived") and b.snoozes:
                b.snoozes -= 1
            b.state, b.due_at, b.done_at = "shown", None, None
        elif action == "l":
            b.snoozes += 1
            if b.snoozes >= _MAX_SNOOZES:
                b.state, b.done_at = "archived", now
            else:
                b.state, b.due_at = "later", now + timedelta(days=_SNOOZE_DAYS)
        else:
            b.state, b.done_at = ("read" if action == "r" else "dropped"), now
        s.add(b)
        s.commit()
        s.refresh(b)
        s.expunge(b)
    return b


_TOAST = {"read": "✅ Nice — marked read", "dropped": "🗑 Dropped",
          "later": f"⏰ Back in {_SNOOZE_DAYS} days", "shown": "↩ Undone",
          "archived": f"📦 Snoozed {_MAX_SNOOZES}× — archived (it's still on X)"}


def handle_press(token: str, chat_id: str, cq: dict) -> None:
    from agents import telegram

    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(chat_id):
        telegram.answer_callback(token, cq["id"], "")
        return
    _, _, rest = (cq.get("data") or "").partition(":")      # 'bm:<action>:<tweet_id>'
    action, _, tweet_id = rest.partition(":")
    b = apply_action(action, tweet_id)
    if b is None:
        telegram.answer_callback(token, cq["id"], "That bookmark isn't saved here anymore")
        return
    telegram.answer_callback(token, cq["id"], _TOAST.get(b.state, ""))
    if msg.get("message_id"):
        telegram.edit_reply_markup(token, chat_id, msg["message_id"],
                                   keyboard(b.tweet_id, b.url, None if b.state == "shown" else b.state))
    logger.info("Bookmark %s -> %s", tweet_id, b.state)


# ---------------------------------------------------------------- the drip
def run_drip(count: int | None = None, refresh: bool = True, lock_wait: float | None = None,
             morning: bool = True, dry_run: bool = False) -> dict:
    """Refresh bookmarks from X (if `refresh`), pick, expand, summarize and send.

    The browser part takes the shared run lock (waiting up to `lock_wait` seconds); if X can't
    be reached, it still sends from what's already saved, just without fresh bookmarks or threads.
    Returns {'sent', 'added', 'refreshed', 'waiting', 'reason'}.
    """
    from config import settings as env
    from pipeline import locks

    token, chat_id = env.telegram_bot_token, env.telegram_chat_id
    out = {"sent": 0, "added": 0, "pruned": 0, "refreshed": False, "waiting": 0, "reason": ""}
    if not dry_run and not (token and chat_id):
        out["reason"] = "Telegram isn't configured"
        logger.warning("Bookmark drip skipped: %s", out["reason"])
        return out
    if not _drip_lock.acquire(blocking=False):
        out["reason"] = "already sending bookmarks"
        return out
    try:
        with get_session() as s:
            cfg = get_settings(s)
            n, model = max(1, count or cfg.bookmark_drip_count), cfg.ollama_model
        if lock_wait is None:
            lock_wait = locks.COLLECT_LOCK_WAIT_SECONDS
        got_lock = True
        if refresh:
            got_lock = locks.acquire("Bookmarks", lock_wait)
            if got_lock:
                try:
                    _refresh(out)
                except Exception as e:
                    logger.exception("Couldn't reach X for bookmarks; using the saved pile")
                    out["reason"] = f"couldn't reach X ({e})"[:200]
                finally:
                    locks.release()
        # Outside the lock: the first ranking of a big pile takes minutes, and collects mustn't wait.
        try:
            _, out["pruned"] = score_pending(model)
        except Exception:
            logger.exception("Ranking bookmarks failed")
        picks = None
        if got_lock and locks.acquire("Bookmarks", lock_wait):
            try:
                picks = _pick_and_expand(n)
            except Exception as e:
                logger.exception("Couldn't open bookmarks on X; sending them without threads")
                out["reason"] = out["reason"] or f"couldn't open posts on X ({e})"[:200]
            finally:
                locks.release()
        if picks is None:
            picks = choose(n)
        out["waiting"] = waiting_count()
        if not picks:
            out["reason"] = out["reason"] or "no bookmarks waiting"
            return out
        for b in picks:
            enrich(b, model)
            _save(b)
        _send(picks, out, token, chat_id, morning, refresh, dry_run)
        return out
    finally:
        _drip_lock.release()


@contextmanager
def _browser():
    """A headless page on the saved X session."""
    from playwright.sync_api import sync_playwright

    from agents.browser import browser_session, session_exists

    if not session_exists():
        raise RuntimeError("no saved X session")
    with sync_playwright() as p, browser_session(p, headless=True) as (_, context):
        yield context.new_page()


def _refresh(out: dict) -> None:
    with get_session() as s:
        known = set(s.exec(select(Bookmark.tweet_id)).all())
    with _browser() as page:
        out["added"] = save_new(scrape(page, known))
    out["refreshed"] = True


def _pick_and_expand(n: int) -> list[Bookmark]:
    picks = choose(n)
    todo = [b for b in picks if not b.expanded and b.url]
    if not todo:
        return picks
    with _browser() as page:
        for b in todo:
            try:
                expand(page, b)
                _save(b)
            except Exception as e:
                logger.warning("Couldn't open bookmark %s: %s", b.url, e)
            page.wait_for_timeout(random.randint(2000, 4000))
    return picks


def _send(picks, out, token, chat_id, morning, refresh, dry_run) -> None:
    from agents import telegram

    left = out["waiting"]
    header = (f"📚 <b>Bookmarks</b> — {len(picks)} for this morning" if morning
              else f"📚 <b>Bookmarks</b> — {len(picks)} from your pile")
    header += f"\n{left} waiting in your pile"
    if out["added"]:
        header += f" · +{out['added']} new from X"
    if out["pruned"]:
        header += f"\nRanked your pile: {out['pruned']} older low-value bookmarks archived"
    if refresh and not out["refreshed"]:
        header += "\n<i>Couldn't check X for new bookmarks today; these are from the saved pile.</i>"
    if dry_run:
        print(header)
        for b in picks:
            print("\n" + format_pick(b))
        out["sent"] = len(picks)
        return
    telegram.send_message(token, chat_id, header, silent=not morning)
    now = utcnow()
    for b in picks:
        if telegram.send_message(token, chat_id, format_pick(b),
                                 reply_markup=keyboard(b.tweet_id, b.url), silent=True):
            b.state, b.shown_at = "shown", now
            _save(b)
            out["sent"] += 1
