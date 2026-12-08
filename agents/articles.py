"""Linked-article context for radar picks: follow a post's t.co link, read the page's title and
description, so the why-line reflects what the article says rather than guessing from the post.

Only for the handful of picks per digest. Defensive by design: public http(s) hosts only
(checked on every redirect hop), at most 5 hops, 6 s timeout, 300 KB read, and any failure just
means "no extra context".
"""
from __future__ import annotations

import html
import ipaddress
import logging
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("articles")

_TIMEOUT = 6
_MAX_BYTES = 300_000
_MAX_HOPS = 5
_UA = "Mozilla/5.0 (compatible; radar-digest/1.0; +link preview)"
_SKIP_HOSTS = ("x.com", "twitter.com", "pic.twitter.com", "t.co")   # (t.co is followed, not read)


def _public(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except OSError:
        return False
    return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):     # we follow redirects ourselves, checking each hop
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_META_REFRESH = re.compile(r'http-equiv=["\']?refresh["\']?[^>]*content=["\']?\d+;\s*url=([^"\'>]+)', re.I)


def _get(url: str) -> tuple[int, dict, str]:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "text/html,*/*;q=0.5"})
    try:
        with _opener.open(req, timeout=_TIMEOUT) as r:
            ctype = r.headers.get("Content-Type", "")
            body = r.read(_MAX_BYTES).decode(r.headers.get_content_charset() or "utf-8", "replace") \
                if "html" in ctype or not ctype else ""
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as e:            # 3xx surface here because we don't follow
        return e.code, dict(e.headers or {}), ""


def resolve(url: str) -> tuple[str, str] | None:
    """Follow redirects (HTTP and meta-refresh) to the final page. Returns (final_url, html)."""
    for _ in range(_MAX_HOPS):
        if not _public(url):
            return None
        status, headers, body = _get(url)
        loc = headers.get("Location") or headers.get("location")
        if 300 <= status < 400 and loc:
            url = urllib.parse.urljoin(url, loc)
            continue
        m = _META_REFRESH.search(body[:5000]) if body else None
        if m and urllib.parse.urlparse(url).hostname == "t.co":
            url = html.unescape(m.group(1).strip())
            continue
        return (url, body) if status == 200 else None
    return None


def _meta(body: str, *names: str) -> str | None:
    for n in names:
        m = re.search(rf'<meta[^>]+(?:property|name)=["\']{re.escape(n)}["\'][^>]*content=["\']([^"\']+)', body, re.I) \
            or re.search(rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']{re.escape(n)}["\']', body, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return None


def summarize_link(url: str) -> dict | None:
    """{'url', 'site', 'title', 'description'} for a link, or None if unreachable/unhelpful."""
    try:
        got = resolve(url)
    except Exception as e:
        logger.info("Link fetch failed for %s: %s", url, e)
        return None
    if not got:
        return None
    final, body = got
    host = (urllib.parse.urlparse(final).hostname or "").removeprefix("www.")
    if any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS) or not body:
        return None
    title = _meta(body, "og:title", "twitter:title")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else None
    desc = _meta(body, "og:description", "description", "twitter:description")
    if not (title or desc):
        return None
    return {"url": final, "site": host, "title": (title or "")[:200], "description": (desc or "")[:400]}


def context_for(tweets: list, max_workers: int = 6) -> dict[str, dict]:
    """{tweet_id: link summary} for tweets with an outbound link (first link each), in parallel."""
    jobs = [(t.tweet_id, t.links[0]) for t in tweets if getattr(t, "links", None)]
    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        results = list(ex.map(lambda j: summarize_link(j[1]), jobs))
    return {tid: r for (tid, _), r in zip(jobs, results) if r}
