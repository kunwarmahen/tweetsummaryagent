"""Quotes, link previews and cut-off posts: captured, carried through, and shown to the model."""
from datetime import datetime, timedelta, timezone

from agents import telegram
from agents.filter import Filter
from agents.threader import ThreadStitcher
from agents.util import full_text
from db.models import ThreadMode
from state import DigestRun, TweetItem


def test_full_text_includes_quote_and_card():
    t = TweetItem("1", "fundstrat", "This is good signal", quote_text="Coinbase discount narrowed",
                  quote_author="joshua_j_lim", card="Datacenter Industry Model")
    s = full_text(t)
    assert s.startswith("This is good signal")
    assert "[quoting @joshua_j_lim: Coinbase discount narrowed]" in s
    assert "[link: Datacenter Industry Model]" in s
    assert full_text(TweetItem("2", "a", "plain")) == "plain"


def test_filter_keeps_comment_free_quotes_drops_bare_media(make_ctx, monkeypatch):
    monkeypatch.setattr(Filter, "_already_seen", lambda self: set())
    monkeypatch.setattr("agents.priority.load_important", lambda: {})
    now = datetime.now(timezone.utc).isoformat()
    st = DigestRun()
    st.raw_tweets = [TweetItem("1", "a", "", quote_text="the real news", created_at=now),
                     TweetItem("2", "a", "", card="Article title", created_at=now),
                     TweetItem("3", "a", "", created_at=now)]          # image/video only
    Filter(make_ctx(time_window_hours=24, exclude_keywords="")).run(st)
    assert [t.tweet_id for t in st.filtered_tweets] == ["1", "2"]


def test_keyword_filter_sees_quoted_text(make_ctx, monkeypatch):
    monkeypatch.setattr(Filter, "_already_seen", lambda self: set())
    monkeypatch.setattr("agents.priority.load_important", lambda: {})
    st = DigestRun()
    st.raw_tweets = [TweetItem("1", "a", "lol", quote_text="airdrop giveaway now",
                               created_at=datetime.now(timezone.utc).isoformat())]
    Filter(make_ctx(time_window_hours=24, exclude_keywords="giveaway")).run(st)
    assert st.filtered_tweets == []


def test_thread_merge_keeps_quote_links_and_truncation(make_ctx):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("1", "a", "root", created_at=base.isoformat(), truncated=True),
        TweetItem("2", "a", "part", created_at=(base + timedelta(seconds=1)).isoformat(),
                  is_self_reply=True, links=["https://t.co/x"], card="Report", quote_text="q",
                  quote_author="b"),
    ]
    ThreadStitcher(make_ctx(thread_mode=ThreadMode.reply, thread_gap_minutes=10)).run(st)
    t = st.filtered_tweets[0]
    assert (t.links, t.card, t.quote_author, t.truncated) == (["https://t.co/x"], "Report", "b", True)


def test_collector_maps_new_fields(make_ctx):
    from agents.collector import Collector
    item = Collector(make_ctx())._to_item({
        "url": "https://x.com/a/status/9", "userName": "A\n@a", "datetime": "2026-01-01T00:00:00Z",
        "text": "", "quoteText": "quoted words", "quoteAuthor": "b",
        "links": ["https://t.co/z"], "card": "Title", "truncated": True}, "a")
    assert (item.text, item.quote_text, item.quote_author) == ("", "quoted words", "b")
    assert item.links == ["https://t.co/z"] and item.card == "Title" and item.truncated


def test_telegram_pick_shows_quote_and_link():
    th = {"summary": "Why", "tweets": [TweetItem("1", "a", "hm", quote_text="big news", quote_author="b",
                                                 card="Story title")]}
    msg = telegram.format_radar_pick(th)
    assert "↪ <i>@b: big news</i>" in msg and "🔗 Story title" in msg


def test_article_meta_parsing_and_private_hosts_refused(monkeypatch):
    from agents import articles
    page = ('<html><head><meta property="og:title" content="Datacenter Model &amp; Forecast">'
            '<meta name="description" content="Site-level forecasts."></head></html>')
    monkeypatch.setattr(articles, "resolve", lambda url: ("https://www.semianalysis.com/x", page))
    got = articles.summarize_link("https://t.co/abc")
    assert got == {"url": "https://www.semianalysis.com/x", "site": "semianalysis.com",
                   "title": "Datacenter Model & Forecast", "description": "Site-level forecasts."}
    assert articles._public("http://127.0.0.1/") is False
    assert articles._public("http://10.0.0.5/") is False
    assert articles._public("file:///etc/passwd") is False


def test_x_links_are_not_articles(monkeypatch):
    from agents import articles
    monkeypatch.setattr(articles, "resolve", lambda url: ("https://x.com/a/status/1", "<title>X</title>"))
    assert articles.summarize_link("https://t.co/abc") is None


def test_why_lines_use_article_and_fill_card(make_ctx, monkeypatch):
    from agents.summarizer import Summarizer
    sm = Summarizer(make_ctx(ollama_model="m"))
    monkeypatch.setattr("agents.articles.context_for", lambda tw: {"1": {
        "site": "ft.com", "title": "Power gap", "description": "Only 2 GW running"}})
    seen = {}
    monkeypatch.setattr(sm, "_chat_json", lambda prompt, system=None: seen.setdefault("p", prompt) and {"lines": []})
    t = TweetItem("1", "a", "FT on power", links=["https://t.co/x"])
    sm._why_lines([t])
    assert "[linked article (ft.com): Power gap — Only 2 GW running]" in seen["p"]
    assert t.card == "Power gap · ft.com"
