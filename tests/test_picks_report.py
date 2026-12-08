from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import accounts_report, bot, feedback, picks, telegram
from agents.picks import follow_ups as real_follow_ups      # bound before conftest stubs it
from db.models import (AccountSetting, ExcludedAccount, FollowedAccount, PickFeedback,
                       PickHistory, RawTweet)
from state import DigestRun, ThemeCluster, TweetItem

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    for mod in (picks, accounts_report, feedback):
        monkeypatch.setattr(mod, "get_session", lambda: Session(engine))
    import agents.priority as pr
    import db.session as dbs
    monkeypatch.setattr(dbs, "get_session", lambda: Session(engine))
    monkeypatch.setattr(accounts_report, "load_important", lambda: {"vipguy": "#f00"})
    # Deterministic "embeddings": texts about the same topic word share a direction.
    topics = ["nvidia", "iran", "fed"]

    def fake_embed(texts, model=None):
        out = []
        for t in texts:
            v = [1.0 if w in t.lower() else 0.0 for w in topics] + [0.1]
            n = sum(x * x for x in v) ** 0.5
            out.append([x / n for x in v])
        return out
    monkeypatch.setattr(picks, "embed_texts", fake_embed)
    return engine


def _delivered(engine, run_id, when, items):
    st = DigestRun(run_id=run_id)
    st.filtered_tweets = [t for t, _ in items]
    st.themes = [ThemeCluster(title=f"@{t.handle}", summary=why, tweet_ids=[t.tweet_id], score=8)
                 for t, why in items]
    return picks.record_delivered(run_id, st, delivered_at=when)


def test_record_delivered_is_idempotent(db):
    items = [(TweetItem("1", "a", "Nvidia earnings"), "Chips again")]
    assert _delivered(db, 1, NOW, items) == 1
    assert _delivered(db, 1, NOW, items) == 0
    with Session(db) as s:
        row = s.exec(select(PickHistory)).one()
    assert row.why == "Chips again" and row.embedding


def test_follow_ups_match_recent_same_story_only(db):
    _delivered(db, 1, NOW - timedelta(days=2), [(TweetItem("1", "a", "Nvidia CEO news"), "Huang shake-up")])
    _delivered(db, 2, NOW - timedelta(days=20), [(TweetItem("2", "b", "Iran talks stall"), "Old Iran")])
    today = [TweetItem("10", "c", "More Nvidia board drama"), TweetItem("11", "d", "Iran deal signed"),
             TweetItem("12", "e", "Fed holds rates")]
    got = real_follow_ups(today, now=NOW)
    assert list(got) == ["10"] and got["10"].startswith("Huang shake-up · ")


def test_recurring_templates_are_not_follow_ups(db):
    _delivered(db, 1, NOW - timedelta(days=7) + timedelta(hours=1),
               [(TweetItem("1", "kob", "Key Events This Week: Nvidia earnings"), "Week ahead")])
    assert real_follow_ups([TweetItem("2", "kob", "Key Events This Week: Nvidia GTC")], now=NOW) == {}


def test_radar_records_vote_boost(make_ctx, monkeypatch):
    from agents.summarizer import Summarizer
    sm = Summarizer(make_ctx(digest_style=None, ollama_model="m", max_themes=8))
    monkeypatch.setattr(sm, "_topics", lambda: [])
    monkeypatch.setattr("agents.priority.load_important", lambda: {})
    monkeypatch.setattr("agents.feedback.load_profile",
                        lambda: feedback.FeedbackProfile(liked=[("a", "x")], account_bias={"a": 1.2}))

    def fake_chat(prompt, system=None):
        if "Rate each" in prompt:
            return {"scores": [{"i": 0, "s": 6}, {"i": 1, "s": 7}]}
        if "REMOVE" in prompt:
            return {"drop": []}
        return {"lines": []}
    monkeypatch.setattr(sm, "_chat_json", fake_chat)
    st = DigestRun(); st.filtered_tweets = [TweetItem("1", "a", "x"), TweetItem("2", "b", "y")]
    sm._summarize_radar(st)
    boost = {th.tweet_ids[0]: th.boost for th in st.themes}
    assert boost == {"1": 1.2, "2": 0.0}


def test_accounts_report_categories_and_buttons(db):
    with Session(db) as s:
        for h in ("noisy", "gem", "vipguy", "hated", "quiet", "blocked"):
            s.add(FollowedAccount(handle=h, last_seen=NOW))
        s.add(ExcludedAccount(handle="blocked"))
        n = 0
        for h, count in (("noisy", 40), ("gem", 10), ("vipguy", 20), ("hated", 5), ("blocked", 50)):
            for _ in range(count):
                n += 1
                s.add(RawTweet(tweet_id=str(n), handle=h, created_at=NOW - timedelta(days=3)))
        for i in range(4):
            s.add(PickHistory(run_id=i, tweet_id=f"g{i}", handle="gem", delivered_at=NOW - timedelta(days=2)))
        for i in range(3):
            s.add(PickFeedback(tweet_id=f"h{i}", handle="hated", verdict=-1, updated_at=NOW))
        s.commit()
    rep = accounts_report.build(now=NOW)
    names = lambda key: [a["handle"] for a in rep[key]]
    assert names("never_picked") == ["noisy"]          # 'blocked' is already excluded
    assert names("promote") == ["gem"]
    assert names("vip_unpicked") == ["vipguy"]
    assert names("disliked") == ["hated"]
    assert names("dormant") == ["quiet"]
    msgs = accounts_report.messages(rep)
    datas = [b["callback_data"] for _, kb in msgs if kb for row in kb["inline_keyboard"] for b in row]
    assert "exc:noisy" in datas and "vip:gem" in datas and "exc:hated" in datas


def test_report_buttons_exclude_and_promote(db, monkeypatch):
    monkeypatch.setattr(telegram, "answer_callback", lambda *a: None)
    with Session(db) as s:
        from db.models import AppSettings
        s.add(AppSettings(id=1)); s.commit()
    cq = lambda data: {"id": "q", "data": data, "message": {"chat": {"id": 42}}}
    bot.handle_button("t", "42", cq("exc:noisy"))
    bot.handle_button("t", "42", cq("vip:gem"))
    bot.handle_button("t", "42", {"id": "q", "data": "exc:x", "message": {"chat": {"id": 7}}})  # stranger
    with Session(db) as s:
        assert [e.handle for e in s.exec(select(ExcludedAccount)).all()] == ["noisy"]
        vip = s.exec(select(AccountSetting)).one()
    assert vip.handle == "gem" and vip.important and vip.color
