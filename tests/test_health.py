from agents import health
from db.models import JobRun


def ok(n=10):
    return JobRun(job="collect", status="ok", primary_count=n)


def err(msg="logged out"):
    return JobRun(job="collect", status="error", error=msg)


def kind(newest_first):
    v = health.evaluate(newest_first)
    return v[0] if v else None


def test_healthy_and_single_blips_are_quiet():
    assert kind([ok(), ok(), ok()]) is None
    assert kind([ok(0), ok(), ok()]) is None          # one empty collect is normal
    assert kind([err(), ok(), ok()]) is None          # one error is a blip
    assert kind([]) is None


def test_two_errors_alert_once():
    assert kind([err(), err(), ok()]) == "error"
    assert "logged out" in health.evaluate([err(), err(), ok()])[1]
    assert kind([err(), err(), err(), ok()]) is None   # already alerted for this streak


def test_three_empties_alert_once():
    assert kind([ok(0), ok(0), ok(0), ok()]) == "empty"
    assert kind([ok(0), ok(0), ok(0), ok(0), ok()]) is None


def test_mixed_bad_streak_alerts():
    assert kind([ok(0), err(), ok(0), ok()]) == "empty"


def test_recovery_after_alerted_streak_only():
    assert kind([ok(12), ok(0), ok(0), ok(0)]) == "recovered"
    assert kind([ok(12), err(), err()]) == "recovered"
    assert kind([ok(12), ok(0), ok()]) is None         # streak never alerted → no recovery note


def test_check_collection_sends(monkeypatch):
    sent = []
    monkeypatch.setattr(health, "notify", lambda text: sent.append(text) or True)

    class FakeSession:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def exec(self, q):
            class R:
                def all(self_inner): return [err("boom"), err("boom"), ok()]
            return R()
    monkeypatch.setattr(health, "get_session", lambda: FakeSession())
    assert health.check_collection() == "error"
    assert "boom" in sent[0]


# ---- per-account silence ----
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from db.models import ExcludedAccount, FollowedAccount, QuietAlert, RawTweet

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def hist_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    n = 0

    def add(handle, days_ago, count):
        nonlocal n
        with Session(engine) as s:
            for _ in range(count):
                n += 1
                s.add(RawTweet(tweet_id=str(n), handle=handle, created_at=NOW - timedelta(days=days_ago)))
            s.commit()
    with Session(engine) as s:
        for h in ("Kobeissi", "steady", "tiny", "gone_blocked"):
            s.add(FollowedAccount(handle=h, last_seen=NOW))
        s.add(FollowedAccount(handle="unfollowed", last_seen=NOW - timedelta(days=30)))
        s.add(ExcludedAccount(handle="gone_blocked"))
        s.commit()
    for h in ("Kobeissi", "unfollowed", "gone_blocked"):
        add(h, 20, 100)          # ~25/week usually…
        add(h, 2, 3)             # …3 this week
    add("steady", 20, 100); add("steady", 2, 25)
    add("tiny", 20, 8); add("tiny", 2, 0)          # too small to judge
    monkeypatch.setattr(health, "get_session", lambda: Session(engine))
    return engine, add


def test_quiet_accounts_flags_only_followed_busy_drops(hist_db):
    quiet = [a["handle"] for a in health.quiet_accounts(NOW) if a["quiet"]]
    assert quiet == ["Kobeissi"]


def test_quiet_alert_once_a_week_then_clears_on_recovery(hist_db, monkeypatch):
    engine, add = hist_db
    sent = []
    monkeypatch.setattr(health, "notify", lambda text: sent.append(text) or True)
    assert health.check_quiet_accounts(NOW) == ["Kobeissi"]
    assert "@Kobeissi: 3 saved this week, usually ~25/week" in sent[0]
    assert health.check_quiet_accounts(NOW + timedelta(days=1)) == []          # no repeat
    add("Kobeissi", 1, 20)                                                     # back to normal
    health.check_quiet_accounts(NOW + timedelta(days=1))
    with Session(engine) as s:
        assert s.exec(select(QuietAlert)).all() == []
