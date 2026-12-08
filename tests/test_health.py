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
