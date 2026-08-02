from agents.summarizer import Summarizer, _coerce_indices, _items_list
from state import DigestRun, TweetItem


def test_coerce_indices_flattens_malformed_shapes():
    # nested lists are what crashed live ("unhashable type: 'list'") on a 213-tweet run
    assert _coerce_indices([[1, 2], [3]]) == [1, 2, 3]
    assert _coerce_indices([1, 2, 3]) == [1, 2, 3]
    assert _coerce_indices(["1", "2", "x"]) == [1, 2]
    assert _coerce_indices([{"index": 5}, {"i": 6}]) == [5, 6]
    assert _coerce_indices([1.0, 2.0]) == [1, 2]
    assert _coerce_indices(None) == []
    assert _coerce_indices("nonsense") == []
    assert _coerce_indices([True, 1]) == [1]   # bools aren't indices


def test_items_list_handles_wrapper_keys():
    assert _items_list({"items": [1]}) == [1]
    assert _items_list({"highlights": [2]}) == [2]
    assert _items_list({"themes": [3]}) == [3]
    assert _items_list([4]) == [4]
    assert _items_list({"other": 1}) == []


def test_highlights_maps_indices(make_ctx, monkeypatch):
    ctx = make_ctx(ollama_model="m", max_themes=2)
    sm = Summarizer(ctx)
    monkeypatch.setattr(
        sm, "_chat_json",
        lambda prompt, system=None: {"items": [{"index": 1, "line": "L1"}, {"index": 2, "line": "L2"}]},
    )
    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("a", "high", "t", likes=50),
        TweetItem("b", "low", "t", likes=3),
    ]
    sm._summarize_highlights(st)
    assert [t.title for t in st.themes] == ["@high", "@low"]   # ranked by engagement
    assert st.themes[0].summary == "L1"


def test_per_account_groups_and_caps(make_ctx, monkeypatch):
    ctx = make_ctx(ollama_model="m", max_themes=1)
    sm = Summarizer(ctx)
    monkeypatch.setattr(sm, "_chat_json", lambda prompt, system=None: {"summary": "did stuff"})
    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("1", "busy", "t1"), TweetItem("2", "busy", "t2"),
        TweetItem("3", "quiet", "t3"),
    ]
    sm._summarize_per_account(st)
    assert len(st.themes) == 1                 # capped to max_themes
    assert st.themes[0].title == "@busy"       # most active account first
    assert set(st.themes[0].tweet_ids) == {"1", "2"}


def test_radar_scores_selects_and_writes_why(make_ctx, monkeypatch):
    """Radar keeps a reserved VIP slot, drops sub-threshold tweets, and attaches why-lines."""
    ctx = make_ctx(ollama_model="m", max_themes=3)
    sm = Summarizer(ctx)
    monkeypatch.setattr(sm, "_topics", lambda: ["AI"])
    monkeypatch.setattr("agents.priority.load_important", lambda: {"vipacct": "#fff"})

    def fake_chat(prompt, system=None):
        if "Rate each tweet" in prompt:                       # scoring pass (order: t0,t1,t2)
            return {"scores": [{"i": 0, "s": 9}, {"i": 1, "s": 2}, {"i": 2, "s": 7}]}
        return {"lines": [{"i": i, "why": f"why{i}"} for i in range(10)]}   # why-line pass
    monkeypatch.setattr(sm, "_chat_json", fake_chat)

    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("t0", "paulg", "big insight"),      # non-VIP, score 9 -> kept
        TweetItem("t1", "spam", "buy now"),           # non-VIP, score 2 -> dropped (< 5)
        TweetItem("t2", "vipacct", "vip take"),       # VIP, score 7 -> reserved slot
    ]
    sm._summarize_radar(st)

    titles = [th.title for th in st.themes]
    assert "@vipacct" in titles and "@paulg" in titles     # VIP reserved + top model pick
    assert "@spam" not in titles                            # sub-threshold dropped
    by_title = {th.title: th for th in st.themes}
    assert by_title["@vipacct"].score == 7
    assert by_title["@paulg"].score == 9
    assert all(th.summary.startswith("why") for th in st.themes)   # why-line attached
    assert all(len(th.tweet_ids) == 1 for th in st.themes)         # one tweet per pick


def test_radar_sanity_gate_drops_junk_spares_vip(make_ctx, monkeypatch):
    """The sanity gate removes support/spam from the model's picks but never touches VIPs."""
    ctx = make_ctx(ollama_model="m", max_themes=8)
    sm = Summarizer(ctx)
    monkeypatch.setattr(sm, "_topics", lambda: ["AI"])
    monkeypatch.setattr("agents.priority.load_important", lambda: {"vipacct": "#fff"})

    def fake_chat(prompt, system=None):
        if "Rate each tweet" in prompt:                      # everything scores high
            return {"scores": [{"i": i, "s": 9} for i in range(3)]}
        if "shortlist" in prompt:                            # sanity gate: drop the support tweet
            return {"drop": [1]}                             # index 1 among non-VIP radar picks
        return {"lines": [{"i": i, "why": f"why{i}"} for i in range(10)]}
    monkeypatch.setattr(sm, "_chat_json", fake_chat)

    st = DigestRun()
    st.filtered_tweets = [
        TweetItem("t0", "paulg", "real insight"),            # non-VIP, kept
        TweetItem("t1", "airline", "reaching out via link"), # non-VIP, dropped by gate
        TweetItem("t2", "vipacct", "vip take"),              # VIP, always spared
    ]
    sm._summarize_radar(st)
    titles = [th.title for th in st.themes]
    assert "@airline" not in titles     # junk removed by the gate
    assert "@paulg" in titles           # good non-VIP survives
    assert "@vipacct" in titles         # VIP spared the gate
