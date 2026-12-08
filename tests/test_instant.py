import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import instant, telegram
from agents.base import AgentContext
from db.models import InstantAlert, ThreadMode, Tweet
from state import TweetItem

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def ago(h):
    return (NOW - timedelta(hours=h)).isoformat()


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(instant, "get_session", lambda: Session(engine))
    return engine


def test_candidates_fresh_unsent_vip_originals(db):
    with Session(db) as s:
        s.add(InstantAlert(tweet_id="3")); s.add(Tweet(tweet_id="4", handle="vip", text="x")); s.commit()
    tw = [TweetItem("1", "VIP", "news", created_at=ago(1)),
          TweetItem("2", "vip", "old", created_at=ago(10)),            # stale
          TweetItem("3", "vip", "sent", created_at=ago(1)),            # already alerted
          TweetItem("4", "vip", "digested", created_at=ago(1)),        # already in a digest
          TweetItem("5", "other", "not vip", created_at=ago(1)),
          TweetItem("6", "vip", "rt", created_at=ago(1), is_retweet=True),
          TweetItem("7", "vip", "", created_at=ago(1))]                # nothing to judge
    assert [t.tweet_id for t in instant.candidates(tw, {"vip"}, now=NOW)] == ["1"]


def test_check_sends_standouts_once(db, monkeypatch):
    ctx = AgentContext(config=SimpleNamespace(telegram_bot_token="t", telegram_chat_id="42"),
                       app_settings=SimpleNamespace(instant_alerts=True, instant_alert_threshold=9.0,
                                                    thread_mode=ThreadMode.reply, thread_gap_minutes=10,
                                                    ollama_model="m"),
                       logger=logging.getLogger("t"))
    monkeypatch.setattr("agents.priority.load_important", lambda: {"vip": "#f00"})
    monkeypatch.setattr(instant, "candidates", lambda tw, imp, now=None: tw)
    from agents.summarizer import Summarizer
    monkeypatch.setattr(Summarizer, "_topics", lambda self: [])
    monkeypatch.setattr(Summarizer, "_score_tweets",
                        lambda self, tw, topics, profile=None: {"1": 9.5, "2": 6.0})
    monkeypatch.setattr(Summarizer, "_why_lines", lambda self, picks: {"1": "Big deal"})
    sent = []
    monkeypatch.setattr(telegram, "send_message",
                        lambda tok, chat, text, reply_markup=None, silent=False: sent.append((text, reply_markup)) or True)
    now = datetime.now(timezone.utc).isoformat()
    tw = [TweetItem("1", "vip", "Fed cuts", created_at=now), TweetItem("2", "vip", "meh", created_at=now)]
    assert instant.check(ctx, tw) == 1
    assert "⚡" in sent[0][0] and "Big deal" in sent[0][0]
    assert sent[0][1]["inline_keyboard"][0][0]["callback_data"] == "fb:+:1"
    with Session(db) as s:
        assert [a.tweet_id for a in s.exec(select(InstantAlert)).all()] == ["1"]


def test_check_off_when_disabled_or_no_telegram(db):
    off = AgentContext(config=SimpleNamespace(telegram_bot_token="t", telegram_chat_id="42"),
                       app_settings=SimpleNamespace(instant_alerts=False), logger=logging.getLogger("t"))
    assert instant.check(off, [TweetItem("1", "vip", "x")]) == 0
    no_tg = AgentContext(config=SimpleNamespace(telegram_bot_token="", telegram_chat_id=""),
                         app_settings=SimpleNamespace(instant_alerts=True), logger=logging.getLogger("t"))
    assert instant.check(no_tg, [TweetItem("1", "vip", "x")]) == 0
