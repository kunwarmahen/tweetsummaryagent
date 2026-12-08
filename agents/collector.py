"""Collector agent — Playwright browser scraping of the following list.

Reuses the saved session, enumerates the accounts you follow (minus the blocklist),
and scrapes each account's recent tweets into the shared state.

NOTE: uses Playwright's *sync* API, so this must run in a worker thread, never directly
inside an asyncio event loop (the scheduler/Run-now path runs it off-thread).
"""
from __future__ import annotations

from timeutil import utcnow
import random
import re
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright
from sqlmodel import select

from agents import selectors
from agents.base import Agent
from agents.browser import browser_session, session_exists
from auth.login import load_handle
from db.models import AccountSetting, ExcludedAccount, RawTweet
from db.session import get_session, get_settings
from state import DigestRun, TweetItem

_STATUS_RE = re.compile(r"/status/(\d+)")
_HANDLE_RE = re.compile(r"@([A-Za-z0-9_]+)")
_COUNT_RE = re.compile(r"([\d,.]+)")

# JS run in-page to extract every visible tweet at once (robust + fast).
#
# Thread / reply detection: X dropped the "Replying to @x" label from with_replies timelines, so
# we read its conversation markup instead. A tweet that continues the one above it has a short
# vertical connector line at the very top of its avatar column, and connected tweets sit in
# adjacent timeline cells (groups are separated by empty spacer cells). Walking each connected
# group back to its first tweet gives `chainRoot`: the author whose post started the chain.
#   chainRoot == the account itself  -> a self-thread continuation (stitched into one item)
#   chainRoot == someone else        -> a reply in someone else's conversation (dropped)
#   chainRoot === null with chained  -> the chain's start scrolled out of the virtualized list;
#                                       the caller keeps whatever it recorded on an earlier pass.
_EXTRACT_JS = """
() => {
  const handleOf = a => {
    const un = a.querySelector('[data-testid="User-Name"]');
    const line = un ? un.innerText.split('\\n').find(s => s.startsWith('@')) : null;
    return line ? line.slice(1) : null;
  };
  const hasTopConnector = a => {
    const ar = a.getBoundingClientRect();
    for (const el of a.querySelectorAll('div')) {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.width <= 3 && r.height >= 2 && r.height <= 24 &&
          r.top - ar.top <= 4 && r.left - ar.left < 80) return true;
    }
    return false;
  };
  const out = [];
  let prevWasTweet = false, root = null;
  for (const cell of document.querySelectorAll('[data-testid="cellInnerDiv"]')) {
    const a = cell.querySelector('article[data-testid="tweet"]');
    if (!a) { prevWasTweet = false; root = null; continue; }
    const author = handleOf(a);
    const chained = hasTopConnector(a);
    if (!chained) root = author;                 // starts a new group
    else if (!prevWasTweet) root = null;         // its predecessor isn't rendered
    prevWasTweet = true;

    // A quoted post sits in a nested role="link" box with its own User-Name. Split the author's
    // own words from the quoted post (a quote with no comment has no own text at all).
    const quoteBox = el => {
      const q = el.closest('div[role="link"]');
      return q && a.contains(q) && q.querySelector('[data-testid="User-Name"]') ? q : null;
    };
    const texts = Array.from(a.querySelectorAll('[data-testid="tweetText"]'));
    const textEl = texts.find(t => !quoteBox(t)) || null;
    const quoteEl = texts.find(t => quoteBox(t)) || null;
    let quoteAuthor = null;
    if (quoteEl) {
      const un = quoteBox(quoteEl).querySelector('[data-testid="User-Name"]');
      const h = un ? un.innerText.split('\\n').find(s => s.startsWith('@')) : null;
      quoteAuthor = h ? h.slice(1) : null;
    }
    const card = a.querySelector('[data-testid="card.wrapper"]');
    const links = Array.from(new Set(Array.from(a.querySelectorAll('a[href^="https://t.co/"]'))
      .filter(l => !quoteBox(l)).map(l => l.getAttribute('href'))));
    const truncated = !!Array.from(a.querySelectorAll('[data-testid="tweet-text-show-more-link"], button, span'))
      .find(x => !quoteBox(x) && /^show more$/i.test((x.innerText || '').trim()));
    const timeEl = a.querySelector('time');
    const linkEl = timeEl ? timeEl.closest('a') : null;
    const social = a.querySelector('[data-testid="socialContext"]');
    const userName = a.querySelector('[data-testid="User-Name"]');
    const likeEl = a.querySelector('[data-testid="like"]');
    const rtEl = a.querySelector('[data-testid="retweet"]');
    // Explicit "Replying to @handle" context, where X still renders it.
    const rm = (a.innerText || '').match(/Replying to\\s+@(\\w+)/);
    out.push({
      text: textEl ? textEl.innerText : '',
      datetime: timeEl ? timeEl.getAttribute('datetime') : null,
      url: linkEl ? linkEl.href : null,
      social: social ? social.innerText : null,
      userName: userName ? userName.innerText : null,
      like: likeEl ? likeEl.getAttribute('aria-label') : null,
      rt: rtEl ? rtEl.getAttribute('aria-label') : null,
      replyTo: rm ? rm[1] : null,
      quoteText: quoteEl ? quoteEl.innerText : null,
      quoteAuthor: quoteAuthor,
      links: links,
      card: card ? card.innerText.replace(/\\n+/g, ' · ').slice(0, 300) : null,
      truncated: truncated,
      chained: chained,
      chainRoot: chained ? root : null,
    });
  }
  return out;
}
"""

_FOLLOWING_JS = """
() => Array.from(document.querySelectorAll('[data-testid="UserCell"]')).map(c => {
  const link = c.querySelector('a[href^="/"]');
  return link ? link.getAttribute('href').replace(/^\\//, '') : null;
}).filter(h => h && !h.includes('/'))
"""


def _parse_count(label: str | None) -> int:
    if not label:
        return 0
    m = _COUNT_RE.search(label.replace(",", ""))
    if not m:
        return 0
    val = m.group(1)
    try:
        return int(float(val))
    except ValueError:
        return 0


class Collector(Agent):
    name = "collector"

    # Consecutive empty timelines that look like rate-limiting before we react.
    _EMPTY_STREAK_LIMIT = 8
    # How many times we'll cool down and resume before giving up on the run.
    _MAX_COOLDOWNS = 2
    # Base cooldown (scaled by attempt number) when throttling is suspected.
    _COOLDOWN_MS = 60_000
    # Post pages opened per run to recover what the Posts tab hides: thread parts past the 2nd,
    # and the full text of long posts the timeline cuts off. Bounded to stay gentle on X.
    _EXPAND_MAX = 8

    def __init__(self, ctx, max_accounts: int | None = None, skip_known: bool = True):
        super().__init__(ctx)
        self.max_accounts = max_accounts
        self.skip_known = skip_known        # don't re-scrape tweets already in the archive
        self._limits: dict[str, int] = {}   # per-handle tweet caps, populated in run()
        self._known: set[str] = set()       # tweet_ids already archived (early-stop scrolling)

    def _excluded_handles(self) -> set[str]:
        with get_session() as session:
            rows = session.exec(select(ExcludedAccount)).all()
        return {r.handle.lstrip("@").lower() for r in rows}

    def _known_ids(self) -> set[str]:
        """tweet_ids already in the raw archive — so frequent runs skip what we've seen."""
        with get_session() as session:
            return set(session.exec(select(RawTweet.tweet_id)).all())

    def _account_limits(self) -> dict[str, int]:
        """Per-handle max-tweets overrides (lowercased handle -> cap)."""
        with get_session() as session:
            rows = session.exec(select(AccountSetting)).all()
        return {r.handle.lstrip("@").lower(): r.max_tweets for r in rows}

    def _max_for(self, handle: str) -> int:
        return self._limits.get(handle.lower(), self.ctx.app_settings.max_tweets_per_account)

    def _record_following(self, handles: list[str]) -> None:
        """Remember who you follow (for the quiet-account check and the cleanup report)."""
        from db.models import FollowedAccount

        now = utcnow()
        with get_session() as s:
            rows = {r.handle.lower(): r for r in s.exec(select(FollowedAccount)).all()}
            for h in handles:
                row = rows.get(h.lower()) or FollowedAccount(handle=h, first_seen=now)
                row.last_seen = now
                s.add(row)
            s.commit()

    def _advance_cursor(self, value: int) -> None:
        """Persist the round-robin scrape offset for the next collection run."""
        with get_session() as session:
            row = get_settings(session)
            row.collect_cursor = value
            session.add(row)
            session.commit()
        self.log.info("Collection cursor -> %d", value)

    def _scroll(self, page, rounds: int, pause_ms: int = 1200) -> None:
        for _ in range(rounds):
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(pause_ms + random.randint(0, 600))

    def _enumerate_following(self, page, my_handle: str) -> list[str]:
        page.goto(selectors.following_url(my_handle), wait_until="domcontentloaded")
        try:
            page.wait_for_selector(selectors.USER_CELL, timeout=15_000)
        except Exception:
            self.log.warning("No following cells found for @%s", my_handle)
            return []
        seen: dict[str, None] = {}
        for _ in range(30):  # scroll the following list
            for h in page.evaluate(_FOLLOWING_JS):
                seen.setdefault(h, None)
            self._scroll(page, rounds=1)
        return list(seen.keys())

    def _check_session(self, page) -> None:
        """Fail fast with a clear message if the saved session is no longer logged in."""
        page.goto(f"{selectors.BASE}/home", wait_until="domcontentloaded")
        try:
            page.wait_for_selector(selectors.PROFILE_LINK, timeout=15_000)
        except Exception:
            raise RuntimeError(
                "X session is not active (you appear logged out). Make sure you're logged into "
                "X in Google Chrome, then run `python main.py import-profile`."
            )

    def _scrape_account(self, page, handle: str, cutoff: datetime,
                        with_replies: bool = False, attempts: int = 2) -> list[TweetItem]:
        url = selectors.with_replies_url(handle) if with_replies else selectors.profile_url(handle)
        loaded = False
        for attempt in range(attempts):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_selector(selectors.TWEET, timeout=15_000)
                loaded = True
                break
            except Exception:
                if attempt < attempts - 1:
                    backoff = 3000 * (attempt + 1) + random.randint(0, 1500)
                    page.wait_for_timeout(backoff)  # transient slowness/throttle — retry
        if not loaded:
            self.log.warning("No tweets visible for @%s (after %d attempts)", handle, attempts)
            return []

        items: dict[str, TweetItem] = {}
        max_per = self._max_for(handle)
        reached_known = False
        reached_old = False
        for _ in range(15):  # scroll the profile timeline
            for raw in page.evaluate(_EXTRACT_JS):
                item = self._to_item(raw, fallback_handle=handle)
                if item is None or item.created_at is None:
                    continue
                if raw.get("chained") and not raw.get("chainRoot") and not raw.get("replyTo"):
                    continue   # chain start unmounted: classified on an earlier pass, if ever
                if with_replies and item.handle.lower() != handle.lower():
                    continue   # with_replies interleaves other people's tweets
                if item.reply_to and not item.is_self_reply:
                    continue   # a reply inside someone else's conversation
                # A pinned tweet sits on top regardless of age, so it says nothing about where
                # already-archived territory begins — it must not trigger the early stop.
                pinned = "pinned" in (raw.get("social") or "").lower()
                # Already archived → everything below is older and also archived, so we can
                # stop scrolling once this page is processed (timeline is newest-first).
                if self.skip_known and item.tweet_id in self._known:
                    reached_known = reached_known or not pinned
                    continue
                created = datetime.fromisoformat(item.created_at.replace("Z", "+00:00"))
                if created < cutoff:
                    # Past the window: nothing further down is in range either. Pinned tweets and
                    # reposts carry out-of-order dates, so only an ordinary post proves it.
                    reached_old = reached_old or not (pinned or item.is_retweet)
                    continue
                items[item.tweet_id] = item
            if len(items) >= max_per or reached_known or reached_old:
                break
            self._scroll(page, rounds=1)
        return list(items.values())[:max_per]

    # ---- expansion: open a post's own page for what the timeline hid -----------------------
    @staticmethod
    def _expansion_candidates(tweets: list[TweetItem], important: set[str]) -> list[TweetItem]:
        """Thread roots (a chain with at least one continuation here) and cut-off long posts,
        most valuable first: important accounts, then engagement."""
        def key(t):
            return (int(t.tweet_id) if t.tweet_id.isdigit() else 0)

        by_author: dict[str, list[TweetItem]] = {}
        for t in tweets:
            if not t.is_retweet:
                by_author.setdefault(t.handle.lower(), []).append(t)
        picked: dict[str, TweetItem] = {}
        for group in by_author.values():
            group.sort(key=key)
            root = None
            for t in group:
                if not t.is_self_reply:
                    root = t
                    if t.truncated:
                        picked[t.tweet_id] = t
                elif root is not None:
                    picked[root.tweet_id] = root      # has a continuation: may have more parts
        return sorted(picked.values(),
                      key=lambda t: (t.handle.lower() in important, t.likes + t.retweets),
                      reverse=True)

    def _expand(self, page, state: DigestRun) -> None:
        """Open up to _EXPAND_MAX post pages: replace cut-off text with the full post and add the
        thread parts the Posts tab didn't show (it previews only the first two)."""
        from agents.priority import load_important

        candidates = self._expansion_candidates(state.raw_tweets, set(load_important()))
        if not candidates:
            return
        by_id = {t.tweet_id: t for t in state.raw_tweets}
        opened = added = filled = 0
        for root in candidates[:self._EXPAND_MAX]:
            if not root.url:
                continue
            try:
                page.goto(root.url, wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_selector(selectors.TWEET, timeout=15_000)
                page.wait_for_timeout(1500)
                rows = page.evaluate(_EXTRACT_JS)
            except Exception as e:
                self.log.warning("Could not open %s: %s", root.url, e)
                continue
            opened += 1
            a, f = self._apply_expansion(root, rows, by_id, state)
            added, filled = added + a, filled + f
            page.wait_for_timeout(random.randint(2500, 5000))
        self.log.info("Expanded %d post pages: +%d hidden thread parts, %d full texts",
                      opened, added, filled)

    def _apply_expansion(self, root: TweetItem, rows: list[dict], by_id: dict, state: DigestRun):
        """Merge a post page's rows into the batch. Returns (parts added, texts filled)."""
        items = [self._to_item(r, fallback_handle=root.handle) for r in rows]
        idx = next((i for i, t in enumerate(items) if t and t.tweet_id == root.tweet_id), None)
        if idx is None:
            return 0, 0
        added = filled = 0
        focal = items[idx]
        if len(focal.text or "") > len(root.text or ""):
            root.text, root.truncated = focal.text, focal.truncated
            filled += 1
        # On a post page the author's own continuation sits directly under the (large) focal post;
        # the first part has no top connector there, so authorship is the signal. Replies from
        # other people and ads (no url -> None) come after it and end the run.
        for t, r in zip(items[idx + 1:], rows[idx + 1:]):
            if t is None or t.handle.lower() != root.handle.lower():
                break
            if r.get("chained") and (r.get("chainRoot") or root.handle).lower() != root.handle.lower():
                break
            t.reply_to, t.is_self_reply = root.handle, True
            known = by_id.get(t.tweet_id)
            if known is None:
                state.raw_tweets.append(t)
                by_id[t.tweet_id] = t
                added += 1
            elif len(t.text or "") > len(known.text or ""):
                known.text, known.truncated = t.text, t.truncated
                filled += 1
        return added, filled

    def _to_item(self, raw: dict, fallback_handle: str) -> TweetItem | None:
        url = raw.get("url") or ""
        m = _STATUS_RE.search(url)
        if not m:
            return None
        author_handle, author_name = fallback_handle, None
        user_name = raw.get("userName") or ""
        hm = _HANDLE_RE.search(user_name)
        if hm:
            author_handle = hm.group(1)
            author_name = user_name.split("\n")[0].strip() or None
        social = (raw.get("social") or "").lower()
        is_rt = "repost" in social or "retweet" in social
        # An explicit "Replying to" label wins; otherwise the conversation connector tells us
        # whose chain this tweet continues (see _EXTRACT_JS).
        reply_to = raw.get("replyTo") or (raw.get("chainRoot") if raw.get("chained") else None)
        is_self_reply = bool(reply_to) and reply_to.lower() == author_handle.lower()
        return TweetItem(
            tweet_id=m.group(1),
            handle=author_handle,
            author_name=author_name,
            reply_to=reply_to,
            is_self_reply=is_self_reply,
            text=raw.get("text") or "",
            url=url,
            created_at=raw.get("datetime"),
            likes=_parse_count(raw.get("like")),
            retweets=_parse_count(raw.get("rt")),
            is_retweet=is_rt,
            quote_text=raw.get("quoteText") or None,
            quote_author=raw.get("quoteAuthor") or None,
            links=list(raw.get("links") or []),
            card=raw.get("card") or None,
            truncated=bool(raw.get("truncated")),
        )

    def run(self, state: DigestRun) -> DigestRun:
        my_handle = load_handle()
        if not my_handle:
            raise RuntimeError("No saved handle. Run `python main.py login` first.")
        if not session_exists():
            raise RuntimeError("No saved session. Run `python main.py login` first.")

        cutoff = datetime.now(timezone.utc) - timedelta(hours=self.ctx.app_settings.time_window_hours)
        excluded = self._excluded_handles()
        self._limits = self._account_limits()
        if self._limits:
            self.log.info("Per-account tweet limits set for %d account(s)", len(self._limits))
        if self.skip_known:
            self._known = self._known_ids()
            self.log.info("Skipping %d already-archived tweets (early-stop on known)", len(self._known))
        include_rt = self.ctx.app_settings.include_retweets
        # Always the Posts tab. The "with replies" tab was used for thread detection back when the
        # Posts tab hid thread continuations, but by late 2026 X's Replies tab omits most
        # standalone posts (e.g. ~90% of @KobeissiLetter's), while the Posts tab shows every
        # original plus each thread's first continuation, marked with the same connector lines
        # _EXTRACT_JS reads. One page load per account either way.
        with_replies = False

        with sync_playwright() as p, browser_session(p, headless=True) as (browser, context):
            page = context.new_page()

            self._check_session(page)
            following = self._enumerate_following(page, my_handle)
            self.log.info("Found %d followed accounts", len(following))
            if following and not self.max_accounts:
                self._record_following(following)
            targets = [h for h in following if h.lower() not in excluded]
            self.log.info("Scraping %d after excluding %d blocked", len(targets), len(following) - len(targets))

            total = len(targets)                 # filtered list length, in natural follow-order
            start = 0
            test_mode = bool(self.max_accounts)
            if test_mode:
                targets = targets[:self.max_accounts]
                self.log.info("Limiting to first %d accounts (test mode)", len(targets))
            elif total:
                # Round-robin: begin where the previous run stopped so the tail of the following
                # list isn't perpetually starved when runs end early. Cursor is advanced below.
                start = self.ctx.app_settings.collect_cursor % total
                if start:
                    targets = targets[start:] + targets[:start]
                    self.log.info("Rotating scrape order by %d (round-robin cursor)", start)

            empty_streak = 0
            cooldowns = 0
            processed = 0
            for i, handle in enumerate(targets):
                processed = i + 1            # 1-based count of accounts reached (incl. failures)
                try:
                    tweets = self._scrape_account(page, handle, cutoff, with_replies=with_replies)
                except Exception as e:  # one bad account shouldn't kill the run
                    self.log.warning("Failed scraping @%s: %s", handle, e)
                    continue
                if not include_rt:
                    tweets = [t for t in tweets if not t.is_retweet]
                self.log.info("@%s -> %d tweets in window", handle, len(tweets))
                state.raw_tweets.extend(tweets)

                # Many consecutive empty timelines usually mean X is throttling. Rather than
                # abandoning the run (which always starved the same tail accounts), cool down and
                # keep going; only give up if it persists across several cooldowns. The cursor
                # advanced below means the next run resumes wherever we stop — nothing is starved.
                empty_streak = empty_streak + 1 if not tweets else 0
                if empty_streak >= self._EMPTY_STREAK_LIMIT:
                    if cooldowns < self._MAX_COOLDOWNS:
                        cooldowns += 1
                        cooldown_ms = self._COOLDOWN_MS * cooldowns
                        self.log.warning(
                            "%d consecutive empty accounts — likely throttled; cooling down %.0fs "
                            "then continuing (cooldown %d/%d)",
                            empty_streak, cooldown_ms / 1000, cooldowns, self._MAX_COOLDOWNS,
                        )
                        page.wait_for_timeout(cooldown_ms)
                        empty_streak = 0
                        continue
                    next_cursor = (start + processed) % total if total else 0
                    self.log.warning(
                        "Still no tweets after %d cooldowns — stopping early; next run resumes "
                        "from cursor %d (X throttles rapid scraping).",
                        self._MAX_COOLDOWNS, next_cursor,
                    )
                    break

                # Gentle pause between accounts; back off harder as empties accumulate.
                if i < len(targets) - 1:
                    base = random.randint(2500, 5000)
                    page.wait_for_timeout(base + empty_streak * 1500)

            if not test_mode:
                self._expand(page, state)

        # Advance the round-robin cursor past the accounts we reached, so the next run picks up
        # the tail. Skip in test mode (a capped run shouldn't move the production cursor).
        if not test_mode and total:
            self._advance_cursor((start + processed) % total)

        self.log.info("Collected %d raw tweets total", len(state.raw_tweets))
        return state
