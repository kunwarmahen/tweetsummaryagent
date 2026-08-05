import agents.reporter as rep
from state import DigestRun, ThemeCluster, TweetItem


def _state():
    st = DigestRun()
    st.filtered_tweets = [TweetItem("1", "alice", "hello", url="https://x.com/alice/status/1")]
    st.themes = [ThemeCluster(title="T", summary="S", tweet_ids=["1"])]
    return st


def test_reporter_skips_delivery_when_disabled(tmp_path, monkeypatch, make_ctx):
    monkeypatch.setattr(rep.settings, "data_dir", str(tmp_path))
    r = rep.Reporter(make_ctx(deliver=False))
    calls = {"email": 0, "tg": 0}
    monkeypatch.setattr(r, "_send_email", lambda *a, **k: calls.update(email=calls["email"] + 1) or True)
    monkeypatch.setattr(r, "_send_telegram", lambda *a, **k: calls.update(tg=calls["tg"] + 1) or True)

    st = _state()
    r.run(st)
    assert calls == {"email": 0, "tg": 0}            # nothing sent
    assert st.digest_path and (tmp_path / "digests").is_dir()   # but digest still saved


def test_reporter_delivers_when_enabled(tmp_path, monkeypatch, make_ctx):
    monkeypatch.setattr(rep.settings, "data_dir", str(tmp_path))
    r = rep.Reporter(make_ctx(deliver=True))
    calls = {"email": 0, "tg": 0}
    monkeypatch.setattr(r, "_send_email", lambda *a, **k: calls.update(email=calls["email"] + 1) or True)
    monkeypatch.setattr(r, "_send_telegram", lambda *a, **k: calls.update(tg=calls["tg"] + 1) or True)

    r.run(_state())
    assert calls == {"email": 1, "tg": 1}


def test_radar_renders_real_linebreaks_not_literal_br(tmp_path, monkeypatch, make_ctx):
    """Regression: Jinja's Markup.replace escaped the '<br>' arg, so tweet newlines showed as
    literal '<br>' text. Newlines must become real breaks while '&'/'<' stay escaped."""
    from db.models import DigestStyle
    monkeypatch.setattr(rep.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(rep, "load_important", lambda: {})
    r = rep.Reporter(make_ctx(deliver=False, digest_style=DigestStyle.radar,
                              timezone="UTC", max_themes=8))

    st = DigestRun()
    st.filtered_tweets = [TweetItem("1", "alice", "line one\n\nline two & <tag>",
                                    url="https://x.com/alice/status/1")]
    st.themes = [ThemeCluster(title="@alice", summary="why it matters", tweet_ids=["1"], score=9)]
    r.run(st)

    assert "line one<br><br>line two" in st.digest_html    # newlines -> real breaks
    assert "&lt;br&gt;" not in st.digest_html              # not the escaped-literal bug
    assert "&amp;" in st.digest_html and "&lt;tag&gt;" in st.digest_html   # user text still escaped


def test_radar_shows_skipped_toggle_ranked_by_score(tmp_path, monkeypatch, make_ctx):
    """The 'didn't make the cut' peek lists skipped tweets, best-scored first, in a collapsible."""
    from db.models import DigestStyle
    monkeypatch.setattr(rep.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(rep, "load_important", lambda: {})
    r = rep.Reporter(make_ctx(deliver=False, digest_style=DigestStyle.radar,
                              timezone="UTC", max_themes=8))
    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("1", "pick", "the chosen one", url="https://x.com/pick/1"),
        TweetItem("2", "meh", "low score", url="https://x.com/meh/2"),
        TweetItem("3", "near", "almost made it", url="https://x.com/near/3"),
    ]
    st.themes = [ThemeCluster(title="@pick", summary="why", tweet_ids=["1"], score=9)]
    st.tweet_scores = {"1": 9.0, "2": 2.0, "3": 6.0}
    r.run(st)

    assert "<details" in st.digest_html                        # collapsible present
    assert "didn't make the cut" in st.digest_html
    # both non-picked tweets listed, and the higher-scored "near" appears before "meh"
    assert st.digest_html.index("@near") < st.digest_html.index("@meh")
    assert "@pick" not in st.digest_html[st.digest_html.index("<details"):]   # picks not repeated
