from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import ask, bot, telegram
from db.models import AppSettings, RawTweet, TweetEmbedding

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
TOPICS = ["nvidia", "hormuz", "fed"]


def fake_embed(texts, model=None):
    out = []
    for t in texts:
        v = [1.0 if w in t.lower() else 0.0 for w in TOPICS] + [0.05]
        n = sum(x * x for x in v) ** 0.5
        out.append([x / n for x in v])
    return out


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AppSettings(id=1, ollama_model="m"))
        rows = [("1", "kob", "Nvidia falls 8%", 1), ("2", "uw", "Hormuz shipping deal", 1),
                ("3", "rp", "Fed holds rates", 3), ("4", "kob", "Nvidia old news", 20),
                ("5", "x", "", 1)]
        for tid, h, text, days in rows:
            s.add(RawTweet(tweet_id=tid, handle=h, text=text, url=f"https://x.com/{h}/status/{tid}",
                           created_at=NOW - timedelta(days=days)))
        s.add(TweetEmbedding(tweet_id="stale", vec=ask._pack([0.0] * 4), created_at=NOW - timedelta(days=60)))
        s.commit()
    monkeypatch.setattr(ask, "get_session", lambda: Session(engine))
    monkeypatch.setattr(ask, "embed_texts", fake_embed)
    return engine


def test_window_from_question():
    assert ask.window_days("what happened today")[0] == 1
    assert ask.window_days("Fed this month?")[0] == 30
    assert ask.window_days("3d Nvidia news") == (3, "Nvidia news")
    assert ask.window_days("anything on chips")[0] == 7


def test_retrieve_ranks_by_meaning_within_window_and_caches(db):
    hits = ask.retrieve("Nvidia", days=7, now=NOW, k=2)
    assert hits[0].tweet_id == "1"                     # in-window Nvidia; the 20-day-old one is out
    assert "4" not in {h.tweet_id for h in hits}
    with Session(db) as s:
        cached = {e.tweet_id for e in s.exec(select(TweetEmbedding)).all()}
    assert cached == {"1", "2", "3"}                   # empty tweet skipped, stale pruned
    assert len(ask._unpack(ask._pack([0.5, 0.25]))) == 2


def test_answer_cites_grouped_sources(db, monkeypatch):
    class FakeClient:
        def __init__(self, host=None): pass
        def chat(self, model, messages, options):
            assert "[1] @kob" in messages[1]["content"]
            return {"message": {"content": "Nvidia slid [1, 2]; see also [9] and [1]."}}
    monkeypatch.setattr(ask.ollama, "Client", FakeClient)
    res = ask.answer("Nvidia this week", now=NOW)
    assert [r.tweet_id for r in res["sources"]] == [h.tweet_id for h in res["hits"][:2]]   # [9] dropped


def test_cmd_ask_runs_in_background_and_formats(monkeypatch):
    sent = []
    monkeypatch.setattr(telegram, "send_message",
                        lambda tok, chat, text, reply_markup=None, silent=False: sent.append(text) or True)
    r = RawTweet(tweet_id="1", handle="kob", url="https://x.com/kob/status/1")
    monkeypatch.setattr("agents.ask.answer", lambda q: {"answer": "**Down** 8% [1]", "sources": [r],
                                                        "hits": [r], "days": 7, "searched": 1})
    bot.cmd_ask("t", "42", "nvidia?")
    import time
    for _ in range(50):
        if len(sent) >= 2:
            break
        time.sleep(0.02)
    assert "Reading your saved tweets" in sent[0]
    assert "<b>Down</b> 8% [1]" in sent[1] and '[1] <a href="https://x.com/kob/status/1">@kob</a>' in sent[1]
