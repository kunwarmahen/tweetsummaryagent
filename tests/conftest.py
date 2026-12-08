import logging
from types import SimpleNamespace

import pytest

from agents.base import AgentContext


@pytest.fixture
def make_ctx():
    """Build an AgentContext with arbitrary app_settings attributes (no DB)."""
    def _make(**app_settings):
        return AgentContext(
            config=SimpleNamespace(),
            app_settings=SimpleNamespace(**app_settings),
            logger=logging.getLogger("test"),
        )
    return _make


@pytest.fixture(autouse=True)
def _no_real_feedback(monkeypatch):
    """Radar scoring reads the reader's 👍/👎 from the DB; keep tests off the real database."""
    from agents import feedback
    monkeypatch.setattr(feedback, "load_profile", lambda days=30: feedback.FeedbackProfile())


@pytest.fixture(autouse=True)
def _no_real_pick_history(monkeypatch):
    """Radar labels follow-up stories from delivered-pick history; keep tests off the real DB."""
    from agents import picks
    monkeypatch.setattr(picks, "follow_ups", lambda tweets, **k: {})


def use_pipeline_db(monkeypatch, engine):
    """Point every pipeline submodule's get_session at a test engine."""
    from sqlmodel import Session

    from pipeline import admin, archive, records
    for mod in (admin, archive, records):
        monkeypatch.setattr(mod, "get_session", lambda: Session(engine))
