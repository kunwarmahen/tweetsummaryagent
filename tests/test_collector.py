import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import agents.collector as collector_mod
from agents.collector import Collector
from db.models import AppSettings
from state import DigestRun, TweetItem


def _raw(**over):
    raw = {
        "url": "https://x.com/alice/status/123",
        "userName": "Alice\n@alice",
        "datetime": "2026-06-16T10:00:00.000Z",
        "text": "hello",
        "like": "3 Likes",
        "rt": "1 repost",
        "replyTo": None,
    }
    raw.update(over)
    return raw


def test_to_item_flags_self_reply(make_ctx):
    c = Collector(make_ctx())
    item = c._to_item(_raw(replyTo="alice"), fallback_handle="alice")
    assert item.reply_to == "alice"
    assert item.is_self_reply is True


def test_to_item_reply_to_other_is_not_self(make_ctx):
    c = Collector(make_ctx())
    item = c._to_item(_raw(replyTo="bob"), fallback_handle="alice")
    assert item.reply_to == "bob"
    assert item.is_self_reply is False


def test_to_item_original_has_no_reply(make_ctx):
    c = Collector(make_ctx())
    item = c._to_item(_raw(replyTo=None), fallback_handle="alice")
    assert item.reply_to is None
    assert item.is_self_reply is False


def test_to_item_returns_none_without_status_url(make_ctx):
    c = Collector(make_ctx())
    assert c._to_item(_raw(url="https://x.com/alice"), fallback_handle="alice") is None


def test_max_for_uses_override_then_default(make_ctx):
    c = Collector(make_ctx(max_tweets_per_account=50))
    c._limits = {"alice": 10}            # as loaded from AccountSetting rows
    assert c._max_for("alice") == 10     # per-account override
    assert c._max_for("Alice") == 10     # case-insensitive
    assert c._max_for("bob") == 50       # falls back to global default


@pytest.fixture
def mem_db(monkeypatch):
    """Isolated in-memory DB with a seeded settings row for cursor tests."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AppSettings(id=1))
        s.commit()
    monkeypatch.setattr(collector_mod, "get_session", lambda: Session(engine))
    monkeypatch.setattr(collector_mod, "get_settings", lambda s: s.get(AppSettings, 1))
    return engine


def test_advance_cursor_persists_round_robin_offset(make_ctx, mem_db):
    c = Collector(make_ctx())
    c._advance_cursor(7)               # next run should resume from offset 7
    with Session(mem_db) as s:
        assert s.get(AppSettings, 1).collect_cursor == 7


# ---- conversation-connector thread detection (X no longer shows "Replying to" here) ----

def test_to_item_chain_rooted_at_self_is_self_reply(make_ctx):
    c = Collector(make_ctx())
    item = c._to_item(_raw(chained=True, chainRoot="Alice"), fallback_handle="alice")
    assert item.reply_to == "Alice" and item.is_self_reply is True


def test_to_item_chain_rooted_at_other_is_reply_to_them(make_ctx):
    c = Collector(make_ctx())
    item = c._to_item(_raw(chained=True, chainRoot="bob"), fallback_handle="alice")
    assert item.reply_to == "bob" and item.is_self_reply is False


def test_to_item_explicit_label_wins_and_unchained_is_original(make_ctx):
    c = Collector(make_ctx())
    assert c._to_item(_raw(replyTo="carol", chained=True, chainRoot="alice"),
                      fallback_handle="alice").reply_to == "carol"
    assert c._to_item(_raw(chained=False, chainRoot=None), fallback_handle="alice").reply_to is None


class _FakePage:
    def __init__(self, rows):
        self.rows = rows
    def goto(self, *a, **k): pass
    def wait_for_selector(self, *a, **k): pass
    def wait_for_timeout(self, *a, **k): pass
    def evaluate(self, js): return self.rows
    class mouse:
        @staticmethod
        def wheel(*a, **k): pass


def _row(tid, author, chained=False, root=None):
    return _raw(url=f"https://x.com/{author}/status/{tid}", userName=f"{author}\n@{author}",
                datetime="2099-01-01T00:00:00.000Z", text=f"t{tid}", chained=chained, chainRoot=root)


def test_with_replies_keeps_threads_drops_conversations(make_ctx, monkeypatch):
    from datetime import datetime, timezone
    c = Collector(make_ctx(max_tweets_per_account=50), skip_known=False)
    monkeypatch.setattr(c, "_scroll", lambda page, rounds: None)
    rows = [
        _row(1, "alice"),                                   # original, starts a thread
        _row(2, "alice", chained=True, root="alice"),       # thread part 2
        _row(3, "bob"),                                     # someone else's post…
        _row(4, "alice", chained=True, root="bob"),         # …and alice's reply in it
        _row(5, "alice", chained=True, root=None),          # chain start scrolled away
    ]
    items = c._scrape_account(_FakePage(rows), "alice", datetime(2000, 1, 1, tzinfo=timezone.utc),
                              with_replies=True)
    by_id = {t.tweet_id: t for t in items}
    assert set(by_id) == {"1", "2"}
    assert by_id["2"].is_self_reply and not by_id["1"].is_self_reply


def _posts_row(tid, when, social=None):
    return _raw(url=f"https://x.com/alice/status/{tid}", datetime=when, text=f"t{tid}",
                social=social, chained=False, chainRoot=None)


def _scrolls(c, monkeypatch):
    n = []
    monkeypatch.setattr(c, "_scroll", lambda page, rounds: n.append(1))
    return n


def test_known_pinned_tweet_does_not_stop_the_scroll(make_ctx, monkeypatch):
    from datetime import datetime, timezone
    c = Collector(make_ctx(max_tweets_per_account=50), skip_known=True)
    c._known = {"1"}
    scrolls = _scrolls(c, monkeypatch)
    rows = [_posts_row(1, "2026-01-10T00:00:00.000Z", social="Pinned"),   # old, archived, pinned
            _posts_row(2, "2099-01-01T00:00:00.000Z")]
    items = c._scrape_account(_FakePage(rows), "alice", datetime(2098, 1, 1, tzinfo=timezone.utc))
    assert [t.tweet_id for t in items] == ["2"]
    assert len(scrolls) == 15                      # kept scrolling (pinned isn't a boundary)


def test_known_ordinary_tweet_stops_the_scroll(make_ctx, monkeypatch):
    from datetime import datetime, timezone
    c = Collector(make_ctx(max_tweets_per_account=50), skip_known=True)
    c._known = {"1"}
    scrolls = _scrolls(c, monkeypatch)
    rows = [_posts_row(2, "2099-01-02T00:00:00.000Z"), _posts_row(1, "2099-01-01T00:00:00.000Z")]
    c._scrape_account(_FakePage(rows), "alice", datetime(2098, 1, 1, tzinfo=timezone.utc))
    assert scrolls == []


def test_scroll_stops_past_the_window_but_not_for_reposts(make_ctx, monkeypatch):
    from datetime import datetime, timezone
    cutoff = datetime(2098, 1, 1, tzinfo=timezone.utc)
    c = Collector(make_ctx(max_tweets_per_account=50), skip_known=False)
    scrolls = _scrolls(c, monkeypatch)
    rows = [_posts_row(3, "2099-01-01T00:00:00.000Z"),
            _posts_row(2, "2001-01-01T00:00:00.000Z", social="Alice reposted")]
    c._scrape_account(_FakePage(rows), "alice", cutoff)
    assert len(scrolls) == 15                      # an old repost proves nothing
    scrolls.clear()
    c._scrape_account(_FakePage(rows + [_posts_row(1, "2001-01-01T00:00:00.000Z")]), "alice", cutoff)
    assert scrolls == []                           # an old ordinary post ends the window


def test_extract_js_is_valid_javascript(tmp_path):
    """The in-page extractor is JS inside a Python string; a single-escaped '\\n' becomes a raw
    newline inside a JS string literal and only fails at scrape time. Catch it offline."""
    import shutil
    import subprocess

    from agents.collector import _EXTRACT_JS, _FOLLOWING_JS
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    f = tmp_path / "x.js"
    f.write_text(f"const a = {_EXTRACT_JS};\nconst b = {_FOLLOWING_JS};\n")
    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ---- post-page expansion (hidden thread parts, full text of cut-off posts) ----

def test_expansion_candidates_threads_and_truncated_vip_first():
    from agents.collector import Collector
    tw = [TweetItem("10", "a", "root"), TweetItem("11", "a", "p2", is_self_reply=True),
          TweetItem("20", "b", "long…", truncated=True, likes=5),
          TweetItem("30", "vip", "long…", truncated=True),
          TweetItem("40", "c", "plain", likes=999)]
    got = [t.tweet_id for t in Collector._expansion_candidates(tw, {"vip"})]
    assert got == ["30", "20", "10"]


def test_apply_expansion_fills_text_and_adds_parts(make_ctx):
    c = Collector(make_ctx())
    root = TweetItem("10", "alice", "short…", url="https://x.com/alice/status/10", truncated=True)
    st = DigestRun(); st.raw_tweets = [root, TweetItem("11", "alice", "t11")]
    rows = [_row(9, "bob"),                                   # an ancestor above the focal post
            dict(_row(10, "alice"), text="the full long text"),
            dict(_row(11, "alice"), chained=False),           # no top connector under the focal
            _row(12, "alice", chained=True, root="alice"),    # hidden 3rd part
            _row(13, "carol"),                                # replies start
            _row(14, "alice")]                                # author's later reply: not thread
    added, filled = c._apply_expansion(root, rows, {t.tweet_id: t for t in st.raw_tweets}, st)
    assert (added, filled) == (1, 1)
    assert root.text == "the full long text" and not root.truncated
    new = st.raw_tweets[-1]
    assert new.tweet_id == "12" and new.is_self_reply and new.reply_to == "alice"
