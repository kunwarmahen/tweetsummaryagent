from timeutil import utcnow
from datetime import datetime, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import bot, feedback, telegram
from db.models import AppSettings, PickFeedback, RawTweet
from state import TweetItem


@pytest.fixture
def mem_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AppSettings(id=1, timezone="UTC"))
        s.add(RawTweet(tweet_id="1", handle="SemiAnalysis_", text="BIS export rule on GPUs",
                       created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)))
        s.add(RawTweet(tweet_id="2", handle="rohanpaul_ai", text="New GPU benchmark 100% faster",
                       created_at=datetime(2026, 12, 3, tzinfo=timezone.utc)))
        s.add(RawTweet(tweet_id="3", handle="rohanpaul_ai", text="Looped transformers ship",
                       created_at=datetime(2026, 12, 2, tzinfo=timezone.utc)))
        s.commit()
    for mod in (bot, feedback):
        monkeypatch.setattr(mod, "get_session", lambda: Session(engine))
    return engine


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "send_message",
                        lambda tok, chat, text, reply_markup=None, silent=False:
                        sent.append({"text": text, "kb": reply_markup}) or True)
    return sent


def msg(text, chat=42):
    return {"chat": {"id": chat}, "text": text}


def test_search_all_words_newest_first(mem_db):
    assert [r.tweet_id for r in bot.search("gpu")] == ["2", "1"]
    assert [r.tweet_id for r in bot.search("GPU export")] == ["1"]
    assert [r.tweet_id for r in bot.search("@rohanpaul_ai gpu")] == ["2"]
    assert [r.tweet_id for r in bot.search("100%")] == ["2"]      # % is literal, not a wildcard
    assert bot.search("   ") == []


def test_who_reports_volume_and_votes(mem_db):
    feedback.record("2", 1)
    info = bot.who("@ROHANPAUL_AI")
    assert info["handle"] == "rohanpaul_ai" and info["up"] == 1 and info["down"] == 0
    assert [r.tweet_id for r in info["recent"]] == ["2", "3"]
    assert bot.who("nobody") is None


def test_dispatch_only_serves_our_chat(mem_db, outbox):
    assert bot.handle_message("t", "42", msg("/search gpu", chat=999)) is False
    assert outbox == []
    assert bot.handle_message("t", "42", msg("hello")) is False        # plain text ignored
    assert bot.handle_message("t", "42", msg("/search@RadarBot gpu")) is True
    assert "2 newest matches" in outbox[0]["text"]
    bot.handle_message("t", "42", msg("/nope"))
    assert "Unknown command" in outbox[-1]["text"]


def test_more_pages_through_skipped_with_buttons(monkeypatch, outbox):
    tweets = [TweetItem(str(i), "a", f"t{i}") for i in range(7)]
    monkeypatch.setattr(bot, "_latest_delivered_run", lambda: 5)
    monkeypatch.setattr(bot, "skipped_ranked", lambda rid: (tweets, {"0": 4.0}))
    bot._more_cursor.clear()

    bot.cmd_more("t", "42", "3")
    picks = [m for m in outbox if m["kb"]]
    assert [m["kb"]["inline_keyboard"][0][0]["callback_data"] for m in picks] == \
        ["fb:+:0", "fb:+:1", "fb:+:2"]
    assert "scored 4/10" in picks[0]["text"]
    outbox.clear()
    bot.cmd_more("t", "42", "10")                                     # rest: 4 tweets
    assert len([m for m in outbox if m["kb"]]) == 4
    outbox.clear()
    bot.cmd_more("t", "42", "")
    assert "That's everything" in outbox[0]["text"]
    assert bot._more_cursor[5] == 0                                   # wraps to the top


def test_more_without_a_delivered_digest(monkeypatch, outbox):
    monkeypatch.setattr(bot, "_latest_delivered_run", lambda: None)
    bot.cmd_more("t", "42", "")
    assert "No skipped tweets" in outbox[0]["text"]


def test_poll_once_routes_updates_and_advances_offset(mem_db, monkeypatch, outbox):
    updates = [
        {"update_id": 10, "callback_query": {"id": "a", "data": "fb:+:1",
                                             "message": {"message_id": 7, "chat": {"id": 42}}}},
        {"update_id": 11, "callback_query": {"id": "b", "data": "fb:-:2",
                                             "message": {"message_id": 8, "chat": {"id": 999}}}},
        {"update_id": 12, "message": msg("/help")},
    ]
    acks = []
    monkeypatch.setattr(telegram, "poll_updates", lambda tok, offset=None, timeout=0: updates)
    monkeypatch.setattr(telegram, "answer_callback", lambda t, cid, text: acks.append(cid))
    monkeypatch.setattr(telegram, "edit_reply_markup", lambda *a: None)

    assert bot.poll_once("tok", "42", timeout=0) == 3
    assert acks == ["a", "b"]                                         # both answered, one counted
    assert "Radar bot" in outbox[0]["text"]
    with Session(mem_db) as s:
        assert [r.tweet_id for r in s.exec(select(PickFeedback)).all()] == ["1"]
        assert s.get(AppSettings, 1).telegram_update_offset == 13


def test_poll_once_raises_on_fetch_failure_and_survives_bad_update(mem_db, monkeypatch, outbox):
    monkeypatch.setattr(telegram, "poll_updates", lambda tok, offset=None, timeout=0: None)
    with pytest.raises(RuntimeError):
        bot.poll_once("tok", "42", timeout=0)

    def boom(*a):
        raise ValueError("bad")
    monkeypatch.setattr(telegram, "poll_updates",
                        lambda tok, offset=None, timeout=0: [{"update_id": 20, "message": msg("/help")}])
    monkeypatch.setitem(bot.COMMANDS, "help", boom)
    assert bot.poll_once("tok", "42", timeout=0) == 1                 # logged, not fatal
    with Session(mem_db) as s:
        assert s.get(AppSettings, 1).telegram_update_offset == 21     # moved past it


# ---- /who without knowing the exact spelling ----

@pytest.fixture
def named_db(mem_db):
    with Session(mem_db) as s:
        s.add(RawTweet(tweet_id="9", handle="SemiAnalysis_", author_name="SemiAnalysis",
                       text="x", created_at=utcnow()))
        s.add(RawTweet(tweet_id="10", handle="semianalysis_jobs", author_name="SA Careers",
                       text="y", created_at=utcnow()))
        s.add(RawTweet(tweet_id="11", handle="AswathDamodaran", author_name="Aswath Damodaran",
                       text="z", created_at=utcnow()))
        s.commit()
    return mem_db


def test_resolve_handle_is_forgiving(named_db):
    assert bot.resolve_handle("@semianalysis_") == ["SemiAnalysis_"]        # exact, any case
    assert bot.resolve_handle("SEMIANALYSIS") == ["SemiAnalysis_"]          # underscore ignored
    assert set(bot.resolve_handle("semi")) == {"SemiAnalysis_", "semianalysis_jobs"}
    assert bot.resolve_handle("aswath damodaran") == ["AswathDamodaran"]   # display name
    assert bot.resolve_handle("damodoran") == ["AswathDamodaran"]          # typo → fuzzy
    assert bot.resolve_handle("zzzz") == []


def test_who_ambiguous_offers_buttons_then_button_answers(named_db, outbox, monkeypatch):
    bot.handle_message("t", "42", msg("/who semi"))
    kb = outbox[-1]["kb"]["inline_keyboard"]
    datas = {b["callback_data"] for row in kb for b in row}
    assert datas == {"who:SemiAnalysis_", "who:semianalysis_jobs"}

    monkeypatch.setattr(telegram, "answer_callback", lambda *a: None)
    bot.handle_button("t", "42", {"id": "q", "data": "who:SemiAnalysis_",
                                  "message": {"chat": {"id": 42}}})
    assert "👤 <b>@SemiAnalysis_</b>" in outbox[-1]["text"]


def test_bare_who_suggests_vips_and_voted(named_db, outbox, monkeypatch):
    monkeypatch.setattr("agents.priority.load_important", lambda: {"aswathdamodaran": "#f00"})
    feedback.record("1", 1)                                   # a vote on SemiAnalysis_
    bot.handle_message("t", "42", msg("/who"))
    first_row = outbox[-1]["kb"]["inline_keyboard"][0]
    assert [b["text"] for b in first_row] == ["@AswathDamodaran", "@SemiAnalysis_"]


def test_who_as_reply_to_a_pick(named_db, outbox):
    m = msg("/who")
    m["reply_to_message"] = {"entities": [
        {"type": "text_link", "url": "https://x.com/AswathDamodaran/status/123"}]}
    bot.handle_message("t", "42", m)
    assert "👤 <b>@AswathDamodaran</b>" in outbox[-1]["text"]


def test_poll_routes_who_buttons(mem_db, monkeypatch, outbox):
    called = []
    monkeypatch.setattr(bot, "handle_button", lambda t, c, cq: called.append(cq["data"]))
    monkeypatch.setattr(telegram, "poll_updates", lambda tok, offset=None, timeout=0: [
        {"update_id": 30, "callback_query": {"id": "z", "data": "who:x",
                                             "message": {"chat": {"id": 42}}}}])
    bot.poll_once("tok", "42", timeout=0)
    assert called == ["who:x"]
