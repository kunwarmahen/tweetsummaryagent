import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import feedback, telegram
from agents.feedback import load_profile as real_load_profile   # bound before conftest patches it
from db.models import AppSettings, PickFeedback, RawTweet
from state import TweetItem


@pytest.fixture
def mem_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AppSettings(id=1))
        s.add(RawTweet(tweet_id="1", handle="Alice", text="GPU prices fell 20%"))
        s.add(RawTweet(tweet_id="2", handle="spam", text="Win a free iPhone"))
        s.add(RawTweet(tweet_id="3", handle="Alice", text="New model weights released"))
        s.commit()
    monkeypatch.setattr(feedback, "get_session", lambda: Session(engine))
    return engine


def test_record_upserts_flips_and_clears(mem_db):
    feedback.record("1", 1, "web")
    feedback.record("1", -1, "telegram")          # change of mind: same row, flipped
    with Session(mem_db) as s:
        rows = s.exec(select(PickFeedback)).all()
    assert len(rows) == 1 and rows[0].verdict == -1 and rows[0].source == "telegram"
    assert rows[0].handle == "Alice" and "GPU" in rows[0].text   # copied from the archive
    feedback.record("1", 0)
    with Session(mem_db) as s:
        assert s.exec(select(PickFeedback)).all() == []
    assert feedback.record("1", 5) is None        # junk verdict ignored


def test_profile_examples_and_bias(mem_db):
    feedback.record("1", 1)
    feedback.record("3", 1)
    feedback.record("2", -1)
    prof = real_load_profile()
    assert len(prof.liked) == 2 and prof.disliked == [("spam", "Win a free iPhone")]
    assert prof.account_bias["alice"] == pytest.approx(1.0)      # 2*(2-0)/(2+2)
    assert prof.account_bias["spam"] == pytest.approx(-2 / 3)
    assert prof.adjust("ALICE", 9.5) == 10.0                     # clamped to the scale
    assert prof.adjust("nobody", 4.0) == 4.0
    block = prof.prompt_block()
    assert "VALUABLE" in block and "free iPhone" in block


def test_empty_profile_is_cold_start():
    prof = feedback.FeedbackProfile()
    assert prof.empty and prof.prompt_block() == "" and prof.adjust("x", 6.0) == 6.0


def test_bias_is_capped():
    assert feedback._bias(100, 0) == feedback._BIAS_MAX
    assert feedback._bias(0, 100) == -feedback._BIAS_MAX


def test_handle_callback_parsing():
    assert feedback.handle_callback("fb:+:123") == (1, "123")
    assert feedback.handle_callback("fb:-:123") == (-1, "123")
    assert feedback.handle_callback("fb:?:123") is None
    assert feedback.handle_callback("other") is None


def test_poll_telegram_records_only_our_chat(mem_db, monkeypatch):
    updates = [
        {"update_id": 10, "callback_query": {"id": "a", "data": "fb:+:1",
                                             "message": {"message_id": 7, "chat": {"id": 42}}}},
        {"update_id": 11, "callback_query": {"id": "b", "data": "fb:-:2",
                                             "message": {"message_id": 8, "chat": {"id": 999}}}},
        {"update_id": 12, "message": {"text": "hi"}},
    ]
    acks, edits = [], []
    monkeypatch.setattr(telegram, "answer_callback", lambda t, cid, text: acks.append(cid))
    monkeypatch.setattr(telegram, "edit_reply_markup", lambda t, c, mid, mk: edits.append((mid, mk)))
    monkeypatch.setattr(telegram, "get_updates", lambda tok, offset=None: updates)

    assert feedback.poll_telegram("tok", "42") == 1
    assert acks == ["a", "b"]                                    # both acknowledged, one recorded
    assert edits[0][0] == 7 and "✅ 👍" in str(edits[0][1])
    with Session(mem_db) as s:
        assert [r.tweet_id for r in s.exec(select(PickFeedback)).all()] == ["1"]
        assert s.get(AppSettings, 1).telegram_update_offset == 13


def test_feedback_keyboard_marks_choice():
    kb = telegram.feedback_keyboard("55", -1)["inline_keyboard"][0]
    assert kb[0] == {"text": "👍", "callback_data": "fb:+:55"}
    assert kb[1]["text"] == "✅ 👎"


def test_send_radar_one_message_per_pick_with_buttons(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "send_message",
                        lambda tok, chat, text, reply_markup=None, silent=False:
                        sent.append((text, reply_markup, silent)) or True)
    themes = [{"title": "a", "summary": "Why A", "tweets": [TweetItem("1", "alice", "aaa")]},
              {"title": "b", "summary": "Why B", "tweets": [TweetItem("2", "bob", "bbb")]}]
    assert telegram.send_radar("t", "c", themes, "Monday", 50, {"alice": "#f00"})
    assert len(sent) == 3
    assert "2 picks" in sent[0][0] and sent[0][1] is None and not sent[0][2]   # header notifies
    assert "Why A" in sent[1][0] and "⭐" in sent[1][0] and sent[1][2]         # picks are silent
    assert sent[2][1]["inline_keyboard"][0][0]["callback_data"] == "fb:+:2"


def test_radar_scoring_uses_feedback(make_ctx, monkeypatch):
    from agents.summarizer import Summarizer

    prof = feedback.FeedbackProfile(liked=[("x", "liked tweet")],
                                    account_bias={"bob": -1.5, "alice": 1.0})
    sm = Summarizer(make_ctx(digest_style=None, ollama_model="m", max_themes=8))
    systems = []

    def fake_chat(prompt, system=None):
        systems.append(system)
        return {"scores": [{"i": 0, "s": 5}, {"i": 1, "s": 5}]}
    monkeypatch.setattr(sm, "_chat_json", fake_chat)
    scores = sm._score_tweets([TweetItem("1", "alice", "a"), TweetItem("2", "bob", "b")], ["AI"], prof)
    assert scores == {"1": 6.0, "2": 3.5}
    assert "liked tweet" in systems[0]
