"""Bookmark drip: a few of your X bookmarks each morning, so the pile actually gets read.

    scrape        read x.com/i/bookmarks (History -> Bookmarks); stops at bookmarks it already has
    expand        open a bookmark's own page for the whole thread and the full text of long posts
    score_pending rank the pile once: "still worth reading today?" 0-10 (local model, your topics
                  and votes); old low scorers are archived, so the drip serves the best first
    classify_pending  sort each bookmark by what to do with it: read / try / reference / quick
    choose        today's picks: your newest unseen bookmark, then the best-ranked ones waiting
                  (references are skipped: they're for /ask and /search, not for reading through)
    write_tldr    one local-model call per pick: what it says and the takeaway
    run_drip      the morning job (and /bookmarks): scrape + expand under the run lock, then send
    handle_press  the ✅ Read / ⏰ Later / 🗑 Drop buttons (and undo)

Nothing is changed on X: read / dropped / snoozed state lives only in the `bookmarks` table.
"""
from __future__ import annotations

import html
import json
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
# What to do with a bookmark. 'reference' ones are kept for lookup and never dripped.
KINDS = {"read": ("📖", "Deep read"), "try": ("🛠", "To try"),
         "reference": ("📌", "Reference"), "quick": ("⚡", "Quick")}
KIND_ALIASES = {"read": "read", "deep": "read", "try": "try", "tool": "try", "tools": "try",
                "ref": "reference", "reference": "reference", "quick": "quick"}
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


def waiting_count(kind: str | None = None) -> int:
    cond = Bookmark.state.in_(WAITING)
    if kind:
        cond = cond & (Bookmark.kind == kind)
    with get_session() as s:
        return s.exec(select(func.count(Bookmark.id)).where(cond)).one()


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


# ---------------------------------------------------------------- removing from X (opt-in)
_UNBOOKMARK_MAX = 15          # per morning run, to stay gentle
_UNDO_GRACE_HOURS = 1         # a Read/Drop younger than this may still be undone in Telegram

# The bookmark button of the post itself (not a reply or the post it replies to). Its label ends
# in "Bookmarked" while bookmarked ("127 Bookmarks. Bookmarked") and in "Bookmark" otherwise.
_BOOKMARK_BTN_JS = """
(tid) => {
  const posts = Array.from(document.querySelectorAll('article'))
    .filter(a => !a.parentElement.closest('article'));
  const re = new RegExp('/status/' + tid + '(/|$)');
  const focal = posts.find(a => Array.from(a.querySelectorAll('a[href*="/status/"]'))
    .some(l => re.test(l.getAttribute('href') || '') && !l.closest('[data-slot="embedded-tweet-frame"]')));
  if (!focal) return null;
  return Array.from(focal.querySelectorAll('button[aria-label], [role="button"][aria-label]'))
    .find(b => /bookmark(ed)?$/i.test((b.getAttribute('aria-label') || '').trim())
               && !b.closest('[data-slot="embedded-tweet-frame"]')) || null;
}
"""


def _bookmark_state(page, tweet_id: str) -> str | None:
    """'on' (bookmarked), 'off', or None if the post or its button isn't there."""
    label = page.evaluate(f"(tid) => {{ const b = ({_BOOKMARK_BTN_JS})(tid); "
                          "return b ? b.getAttribute('aria-label') : null; }", tweet_id)
    if label is None:
        return None
    return "on" if label.strip().lower().endswith("bookmarked") else "off"


def unbookmark(page, b: Bookmark) -> bool:
    """Remove one bookmark on X. True once X shows it as not bookmarked (or it already wasn't)."""
    from agents import selectors

    page.goto(b.url, wait_until="domcontentloaded", timeout=30_000)
    page.wait_for_selector(selectors.TWEET, timeout=15_000)
    page.wait_for_timeout(1500)
    state = _bookmark_state(page, b.tweet_id)
    if state != "on":
        return state == "off"
    btn = page.evaluate_handle(f"({_BOOKMARK_BTN_JS})", b.tweet_id).as_element()
    if btn is None:
        return False
    btn.click()
    page.wait_for_timeout(2000)
    return _bookmark_state(page, b.tweet_id) == "off"


def unbookmark_done(page, now: datetime | None = None) -> int:
    """Remove from X the bookmarks you marked Read or Drop (oldest first, a few per run)."""
    now = now or utcnow()
    with get_session() as s:
        rows = list(s.exec(select(Bookmark).where(Bookmark.state.in_(("read", "dropped")),
                                                  Bookmark.removed_on_x == False,  # noqa: E712
                                                  Bookmark.done_at <= now - timedelta(hours=_UNDO_GRACE_HOURS),
                                                  Bookmark.url.is_not(None))
                           .order_by(Bookmark.done_at).limit(_UNBOOKMARK_MAX)).all())
    removed = 0
    for b in rows:
        try:
            ok = unbookmark(page, b)
        except Exception as e:
            logger.warning("Couldn't un-bookmark %s: %s", b.url, e)
            ok = False
        if ok:
            b.removed_on_x = True
            _save(b)
            removed += 1
        page.wait_for_timeout(random.randint(2000, 4000))
    if rows:
        logger.info("Removed %d/%d read or dropped bookmarks from X", removed, len(rows))
    return removed


# ---------------------------------------------------------------- choosing
def choose(n: int, now: datetime | None = None, kind: str | None = None) -> list[Bookmark]:
    """Today's picks. Untapped picks from earlier go back in the queue first.

    With room for two or more, the first is your newest unseen bookmark (it's what you're into
    right now); the rest are the best-ranked waiting ones (snoozed ones once due), newest first
    among equals and among the not-yet-ranked. References are left out unless `kind` asks for
    them; a `kind` restricts every pick to that type.
    """
    now = now or utcnow()
    with get_session() as s:
        stale = s.exec(select(Bookmark).where(Bookmark.state == "shown",
                                              Bookmark.shown_at < now - timedelta(hours=_SHOWN_GRACE_HOURS))).all()
        for b in stale:
            b.state, b.due_at = "later", now + timedelta(days=_IGNORED_DAYS)
            s.add(b)
        s.commit()

        of_kind = (Bookmark.kind == kind) if kind else \
            (Bookmark.kind.is_(None) | (Bookmark.kind != "reference"))
        picks: list[Bookmark] = []
        if n >= 2:
            newest = s.exec(select(Bookmark).where(Bookmark.state == "new", of_kind)
                            .order_by(Bookmark.id.desc())).first()
            if newest:
                picks.append(newest)
        due = (Bookmark.state == "new") | ((Bookmark.state == "later") & (Bookmark.due_at <= now))
        q = select(Bookmark).where(due, of_kind)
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


_KIND_SYSTEM = (
    "You sort posts a reader bookmarked on X by what they should DO with each one:\n"
    "read = a thread, article, paper, talk or long explanation that needs real reading/watching time\n"
    "try = a tool, repo, library, model, prompt, course or technique to try hands-on\n"
    "reference = a list, cheat sheet, roundup of links or resources, or data to look up later, "
    "not read through now\n"
    "quick = the post itself is the whole content: a take, a news item, a chart, a joke\n"
    "Respond ONLY with JSON."
)


def _kind_hint(b: Bookmark) -> str:
    bits = []
    if b.thread_parts > 1:
        bits.append(f"thread of {b.thread_parts} posts")
    elif b.truncated:
        bits.append("long post, cut off")
    if b.links:
        bits.append("has a link" + (f": {b.link_title or b.card}"[:90] if (b.link_title or b.card) else ""))
    return f"({', '.join(bits)}) " if bits else ""


def classify_pending(model: str) -> int:
    """Give a type to every bookmark that has none (any state, so the page can filter all of
    them). A batch the model garbles stays untyped and is retried next run. Returns how many."""
    with get_session() as s:
        rows = list(s.exec(select(Bookmark).where(Bookmark.kind.is_(None))
                           .order_by(Bookmark.id.desc())).all())
    if not rows:
        return 0
    done = 0
    logger.info("Sorting %d bookmarks by type with %s", len(rows), model)
    for start in range(0, len(rows), _SCORE_BATCH):
        batch = rows[start:start + _SCORE_BATCH]
        lines = [f"[{i}] {_kind_hint(b)}@{b.handle}: {_brief(b)}" for i, b in enumerate(batch)]
        prompt = ("Sort each saved post.\n\n" + "\n".join(lines) +
                  '\n\nRespond: {"kinds":[{"i":0,"k":"read"}, ...]} with one entry per index shown; '
                  "k is one of read, try, reference, quick.")
        try:
            data = _chat_json(model, _KIND_SYSTEM, prompt)
        except Exception:
            logger.exception("Sorting batch failed; retrying next run")
            continue
        for e in (data.get("kinds", []) if isinstance(data, dict) else []):
            if not isinstance(e, dict):
                continue
            try:
                b = batch[int(e.get("i"))]
            except (TypeError, ValueError, IndexError):
                continue
            k = KIND_ALIASES.get(str(e.get("k", "")).strip().lower())
            if k and b.kind is None:
                b.kind = k
                _save(b)
                done += 1
        logger.info("Sorted %d/%d bookmarks", min(start + _SCORE_BATCH, len(rows)), len(rows))
    return done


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
    if b.kind in KINDS:
        meta.append(" ".join(KINDS[b.kind]))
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
             morning: bool = True, dry_run: bool = False, kind: str | None = None) -> dict:
    """Refresh bookmarks from X (if `refresh`), pick, expand, summarize and send.

    The browser part takes the shared run lock (waiting up to `lock_wait` seconds); if X can't
    be reached, it still sends from what's already saved, just without fresh bookmarks or threads.
    Returns {'sent', 'added', 'refreshed', 'waiting', 'reason'}.
    """
    from config import settings as env
    from pipeline import locks

    token, chat_id = env.telegram_bot_token, env.telegram_chat_id
    out = {"sent": 0, "added": 0, "pruned": 0, "removed": 0, "refreshed": False, "waiting": 0,
           "reason": "", "kind": kind}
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
            remove_done = cfg.bookmark_unbookmark_on_x
        if lock_wait is None:
            lock_wait = locks.COLLECT_LOCK_WAIT_SECONDS
        got_lock = True
        if refresh:
            got_lock = locks.acquire("Bookmarks", lock_wait)
            if got_lock:
                try:
                    _refresh(out, remove_done)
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
        try:
            classify_pending(model)
        except Exception:
            logger.exception("Sorting bookmarks failed")
        picks = None
        if got_lock and locks.acquire("Bookmarks", lock_wait):
            try:
                picks = _pick_and_expand(n, kind)
            except Exception as e:
                logger.exception("Couldn't open bookmarks on X; sending them without threads")
                out["reason"] = out["reason"] or f"couldn't open posts on X ({e})"[:200]
            finally:
                locks.release()
        if picks is None:
            picks = choose(n, kind=kind)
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


def _refresh(out: dict, remove_done: bool = False) -> None:
    with get_session() as s:
        known = set(s.exec(select(Bookmark.tweet_id)).all())
    with _browser() as page:
        out["added"] = save_new(scrape(page, known))
        out["refreshed"] = True
        if remove_done:
            out["removed"] = unbookmark_done(page)


def _pick_and_expand(n: int, kind: str | None = None) -> list[Bookmark]:
    picks = choose(n, kind=kind)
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
    refs = waiting_count(kind="reference")
    what = f"{len(picks)} {' '.join(KINDS[out['kind']])}" if out.get("kind") in KINDS else str(len(picks))
    header = (f"📚 <b>Bookmarks</b> — {what} for this morning" if morning
              else f"📚 <b>Bookmarks</b> — {what} from your pile")
    header += f"\n{left - refs} waiting in your pile"
    if refs:
        header += f" · {refs} 📌 references kept for /ask"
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


# ---------------------------------------------------------------- the web page (/bookmarks)
TABS = {"waiting": WAITING, "read": ("read",), "dropped": ("dropped",), "archived": ("archived",)}
PAGE_SIZE = 50


def counts() -> dict[str, int]:
    """Bookmarks per page tab, plus 'shown' (sent, awaiting a tap) and 'later' (snoozed)."""
    with get_session() as s:
        by_state = dict(s.exec(select(Bookmark.state, func.count(Bookmark.id)).group_by(Bookmark.state)).all())
    out = {tab: sum(by_state.get(st, 0) for st in states) for tab, states in TABS.items()}
    out.update(shown=by_state.get("shown", 0), later=by_state.get("later", 0),
               total=sum(by_state.values()))
    return out


def _text_cond(q: str):
    """Every word must appear (in the post, its thread, TL;DR or link card); '@handle' narrows."""
    from sqlalchemy import true

    cond = true()
    for tok in q.split():
        if tok.startswith("@") and len(tok) > 1:
            cond = cond & (func.lower(Bookmark.handle) == tok[1:].lower())
        else:
            cond = cond & (Bookmark.text.contains(tok, autoescape=True)
                           | Bookmark.thread_text.contains(tok, autoescape=True)
                           | Bookmark.tldr.contains(tok, autoescape=True)
                           | Bookmark.card.contains(tok, autoescape=True)
                           | Bookmark.quote_text.contains(tok, autoescape=True))
    return cond


def search(q: str, limit: int = 5) -> list[Bookmark]:
    """Bookmarks matching a /search query (any state but dropped), best-ranked first."""
    if not q.strip():
        return []
    with get_session() as s:
        return list(s.exec(select(Bookmark).where(Bookmark.state != "dropped", _text_cond(q))
                           .order_by(Bookmark.worth.is_(None), Bookmark.worth.desc(), Bookmark.id.desc())
                           .limit(limit)).all())


def listing(tab: str = "waiting", q: str = "", page: int = 1,
            kind: str = "") -> tuple[list[Bookmark], int]:
    """One page of a tab, in drip order (best-ranked first), with an optional text/@handle
    search. Returns (rows, total matching)."""
    cond = Bookmark.state.in_(TABS.get(tab, WAITING)) & _text_cond(q)
    if kind in KINDS:
        cond = cond & (Bookmark.kind == kind)
    elif kind == "none":
        cond = cond & Bookmark.kind.is_(None)
    order = ((Bookmark.worth.is_(None), Bookmark.worth.desc(), Bookmark.id.desc()) if tab == "waiting"
             else (Bookmark.done_at.desc(), Bookmark.id.desc()))
    page = max(1, page)
    with get_session() as s:
        total = s.exec(select(func.count(Bookmark.id)).where(cond)).one()
        rows = list(s.exec(select(Bookmark).where(cond).order_by(*order)
                           .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all())
    return rows, total


def kind_counts(tab: str = "waiting") -> dict[str, int]:
    """Bookmarks per type within a tab ('none' = not sorted yet)."""
    with get_session() as s:
        rows = s.exec(select(Bookmark.kind, func.count(Bookmark.id))
                      .where(Bookmark.state.in_(TABS.get(tab, WAITING))).group_by(Bookmark.kind)).all()
    return {(k or "none"): n for k, n in rows}


def set_kind(tweet_id: str, kind: str) -> bool:
    if kind not in KINDS:
        return False
    with get_session() as s:
        b = s.exec(select(Bookmark).where(Bookmark.tweet_id == tweet_id)).first()
        if b is None:
            return False
        b.kind = kind
        s.add(b)
        s.commit()
    return True


def set_state(tweet_id: str, state: str, now: datetime | None = None) -> bool:
    """From the page: 'new' restores (back in the pile, snoozes reset), or read/dropped/archived."""
    if state not in ("new", "read", "dropped", "archived"):
        return False
    with get_session() as s:
        b = s.exec(select(Bookmark).where(Bookmark.tweet_id == tweet_id)).first()
        if b is None:
            return False
        b.state, b.due_at = state, None
        b.done_at = None if state == "new" else (now or utcnow())
        if state == "new":
            b.snoozes = 0
        s.add(b)
        s.commit()
    return True


def set_worth(tweet_id: str, worth: float) -> bool:
    with get_session() as s:
        b = s.exec(select(Bookmark).where(Bookmark.tweet_id == tweet_id)).first()
        if b is None:
            return False
        b.worth = max(0.0, min(10.0, float(worth)))
        s.add(b)
        s.commit()
    return True


def send_one(tweet_id: str) -> bool:
    """Send one particular bookmark to Telegram now (TL;DR included; no browser, so a thread
    that was never opened goes without its later parts). Restores it if it was done."""
    from agents import telegram
    from config import settings as env

    token, chat_id = env.telegram_bot_token, env.telegram_chat_id
    if not (token and chat_id):
        return False
    with get_session() as s:
        b = s.exec(select(Bookmark).where(Bookmark.tweet_id == tweet_id)).first()
        model = get_settings(s).ollama_model
        if b is not None:
            s.expunge(b)
    if b is None:
        return False
    enrich(b, model)
    if not telegram.send_message(token, chat_id, format_pick(b), reply_markup=keyboard(b.tweet_id, b.url)):
        return False
    b.state, b.shown_at, b.due_at, b.done_at = "shown", utcnow(), None, None
    _save(b)
    return True


# ---------------------------------------------------------------- the weekly brief
_BRIEF_NEW_MAX = 15       # this week's new saves
_BRIEF_TOTAL = 24         # topped up with the best of the waiting pile
_BULK_IMPORT = 50         # more "new this week" than this = the first import, not real saves

_BRIEF_SYSTEM = (
    "You write a weekly brief of posts a reader saved on X. Group the numbered posts into 3-6 "
    "themes. For each theme: a short title, and 2-3 sentences on what these posts say TOGETHER "
    "(the shared idea, where they disagree, the concrete specifics). Each post goes in at most "
    "one theme; leave out posts that fit nowhere. Never add facts that aren't in the posts. "
    'Respond ONLY with JSON: {"themes":[{"title":"...","summary":"...","posts":[0,3]}]}'
)


def _brief_items(now: datetime) -> tuple[list[Bookmark], int]:
    """(posts for the brief, how many were saved this week). The week's new saves come first,
    then the best-ranked waiting ones."""
    week = now - timedelta(days=7)
    with get_session() as s:
        new = list(s.exec(select(Bookmark).where(Bookmark.first_seen >= week, Bookmark.state != "dropped")
                          .order_by(Bookmark.id.desc())).all())
        if len(new) > _BULK_IMPORT:
            new = []          # the week of the first import: every bookmark looks "new"
        new = new[:_BRIEF_NEW_MAX]
        seen = {b.id for b in new}
        best = s.exec(select(Bookmark).where(Bookmark.state.in_(WAITING), Bookmark.worth.is_not(None))
                      .order_by(Bookmark.worth.desc(), Bookmark.id.desc()).limit(_BRIEF_TOTAL)).all()
    items = new + [b for b in best if b.id not in seen]
    return items[:_BRIEF_TOTAL], len(new)


def _week_stats(now: datetime) -> dict:
    week = now - timedelta(days=7)
    with get_session() as s:
        done = dict(s.exec(select(Bookmark.state, func.count(Bookmark.id))
                           .where(Bookmark.done_at >= week).group_by(Bookmark.state)).all())
        snoozed = s.exec(select(func.count(Bookmark.id)).where(Bookmark.state == "later")).one()
    return {"read": done.get("read", 0), "dropped": done.get("dropped", 0), "snoozed": snoozed,
            "waiting": waiting_count()}


def weekly_brief(now: datetime | None = None, send: bool = True) -> dict | None:
    """Group this week's saves (and the best of the pile) into themes; store it and send it."""
    from db.models import BookmarkBrief

    now = now or utcnow()
    items, n_new = _brief_items(now)
    if not items:
        return None
    with get_session() as s:
        model = get_settings(s).ollama_model
    lines = [f"[{i}] @{b.handle}: {(b.tldr or '')} {_brief(b)}"[:600] for i, b in enumerate(items)]
    data = _chat_json(model, _BRIEF_SYSTEM, "Saved posts:\n" + "\n".join(lines), temperature=0.3)
    themes = []
    used: set[int] = set()
    for t in (data.get("themes", []) if isinstance(data, dict) else []):
        if not isinstance(t, dict):
            continue
        idx = []
        for i in t.get("posts") or []:
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(items) and i not in used:
                used.add(i)
                idx.append(i)
        if idx:
            themes.append({"title": str(t.get("title", "")).strip() or "Theme",
                           "summary": str(t.get("summary", "")).strip(),
                           "posts": [{"tweet_id": items[i].tweet_id, "handle": items[i].handle,
                                      "url": items[i].url,
                                      "line": (items[i].tldr or items[i].text or "").replace("\n", " ")[:160]}
                                     for i in idx]})
    if not themes:
        logger.warning("Weekly brief: the model returned no usable themes")
        return None
    brief = {"week_ending": now.date().isoformat(), "new_saves": n_new, "stats": _week_stats(now),
             "themes": themes}
    with get_session() as s:
        s.add(BookmarkBrief(created_at=now, data=json.dumps(brief)))
        s.commit()
    if send:
        _send_brief(brief)
    return brief


def latest_brief() -> dict | None:
    from db.models import BookmarkBrief

    with get_session() as s:
        row = s.exec(select(BookmarkBrief).order_by(BookmarkBrief.id.desc())).first()
    if row is None:
        return None
    data = json.loads(row.data or "{}")
    data["created_at"] = row.created_at
    return data


def format_brief(brief: dict) -> list[str]:
    """Telegram messages: a stats header, then one block per theme (packed under the limit)."""
    from agents import telegram

    st = brief["stats"]
    head = (f"🗂 <b>Your week in bookmarks</b>\n"
            f"Read {st['read']} · dropped {st['dropped']} · {st['snoozed']} snoozed · "
            f"{st['waiting']} waiting")
    if brief.get("new_saves"):
        head += f" · {brief['new_saves']} saved this week"
    blocks = []
    for t in brief["themes"]:
        posts = "\n".join(f'• <a href="{_esc(p["url"])}">@{_esc(p["handle"])}</a> {_esc(p["line"])}'
                          if p.get("url") else f'• @{_esc(p["handle"])} {_esc(p["line"])}'
                          for p in t["posts"])
        blocks.append(f"<b>{_esc(t['title'])}</b>\n{_esc(t['summary'])}\n{posts}")
    msgs, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 2 > telegram._MAX_LEN:
            msgs.append(cur)
            cur = b
        else:
            cur += "\n\n" + b
    msgs.append(cur)
    return msgs


def _send_brief(brief: dict) -> None:
    from agents import telegram
    from config import settings as env

    if not (env.telegram_bot_token and env.telegram_chat_id):
        return
    for i, m in enumerate(format_brief(brief)):
        telegram.send_message(env.telegram_bot_token, env.telegram_chat_id, m, silent=i > 0)
