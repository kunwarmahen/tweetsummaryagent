from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from agents import bookmarks, bot, telegram
from db.models import AppSettings, Bookmark
from state import TweetItem

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AppSettings(id=1, timezone="UTC", bookmark_drip_count=3))
        s.commit()
    for mod in (bookmarks, bot):
        monkeypatch.setattr(mod, "get_session", lambda: Session(engine))
    return engine


def _tweet(i, handle="alice", text="hello"):
    return TweetItem(tweet_id=str(i), handle=handle, text=text, url=f"https://x.com/{handle}/status/{i}",
                     created_at="2026-10-01T10:00:00.000Z")


def _rows(engine):
    with Session(engine) as s:
        return {b.tweet_id: b for b in s.exec(select(Bookmark)).all()}


def _seed(n):
    # the bookmarks page lists newest first
    return bookmarks.save_new([_tweet(i) for i in range(n, 0, -1)])


def test_save_new_inserts_oldest_first_and_skips_known(db):
    assert _seed(3) == 3
    by_tid = _rows(db)
    assert by_tid["1"].id < by_tid["2"].id < by_tid["3"].id      # higher id = more recent
    assert by_tid["1"].posted_at is not None and by_tid["1"].state == "new"
    assert bookmarks.save_new([_tweet(4), _tweet(3)]) == 1


def _set(engine, **worth):
    with Session(engine) as s:
        for b in s.exec(select(Bookmark)).all():
            if b.tweet_id in worth:
                b.worth = worth[b.tweet_id]
                s.add(b)
        s.commit()


def test_choose_newest_then_best_ranked(db):
    _seed(6)
    _set(db, **{"1": 9.0, "2": 3.0, "3": 9.0, "5": 6.0})
    # newest unseen first, then by worth (newer first on ties), unranked last
    assert [b.tweet_id for b in bookmarks.choose(5, now=NOW)] == ["6", "3", "1", "5", "2"]
    assert [b.tweet_id for b in bookmarks.choose(1, now=NOW)] == ["3"]   # one: just the best


def test_choose_skips_shown_and_snoozed_until_due_and_requeues_ignored(db):
    _seed(4)
    with Session(db) as s:
        rows = {b.tweet_id: b for b in s.exec(select(Bookmark)).all()}
        rows["1"].state, rows["1"].shown_at = "shown", NOW - timedelta(hours=2)    # just sent
        rows["2"].state, rows["2"].due_at = "later", NOW + timedelta(days=1)       # snoozed
        rows["3"].state, rows["3"].shown_at = "shown", NOW - timedelta(days=1)     # ignored
        for b in rows.values():
            s.add(b)
        s.commit()
    assert [b.tweet_id for b in bookmarks.choose(3, now=NOW)] == ["4"]
    r = _rows(db)
    assert r["3"].state == "later" and r["3"].snoozes == 0      # ignoring isn't a snooze
    # (#4 was only chosen, never sent, so it is still the newest unseen; the rest are unranked,
    # so newest first)
    assert [b.tweet_id for b in bookmarks.choose(3, now=NOW + timedelta(days=3))] == ["4", "3", "2"]


def test_later_three_times_archives_and_undo_restores(db):
    _seed(1)
    assert bookmarks.apply_action("l", "1", now=NOW).state == "later"
    assert bookmarks.apply_action("l", "1", now=NOW).state == "later"
    b = bookmarks.apply_action("l", "1", now=NOW)
    assert b.state == "archived" and b.snoozes == 3
    b = bookmarks.apply_action("u", "1", now=NOW)
    assert b.state == "shown" and b.snoozes == 2 and b.done_at is None
    assert bookmarks.apply_action("r", "1", now=NOW).state == "read"
    assert bookmarks.apply_action("x", "1") is None and bookmarks.apply_action("r", "999") is None


def test_keyboard_has_open_link_and_status_after_a_tap():
    kb = bookmarks.keyboard("7", "https://x.com/a/status/7")
    assert kb["inline_keyboard"][0][0]["url"].endswith("/7")
    assert [b["callback_data"] for b in kb["inline_keyboard"][1]] == ["bm:r:7", "bm:l:7", "bm:d:7"]
    done = bookmarks.keyboard("7", None, "read")["inline_keyboard"]
    assert len(done) == 1 and done[0][0]["callback_data"] == "bm:u:7"


def test_format_pick_shows_tldr_thread_and_read_time():
    b = Bookmark(tweet_id="1", handle="al<ice", url="https://x.com/a/status/1", text="word " * 300,
                 thread_text="more " * 160, thread_parts=5, tldr="GPUs got <cheaper>",
                 posted_at=NOW, link_title="The article", link_site="example.com")
    out = bookmarks.format_pick(b)
    assert "<b>GPUs got &lt;cheaper&gt;</b>" in out and "@al&lt;ice" in out
    assert "🧵 5 posts" in out and "~2 min + article" in out and "posted Dec 18" in out
    assert "🔗 The article — example.com" in out and "…" in out


def test_short_lone_post_needs_no_tldr():
    assert not bookmarks.needs_tldr(Bookmark(tweet_id="1", text="short take"))
    assert bookmarks.needs_tldr(Bookmark(tweet_id="1", text="x", thread_parts=3))
    assert bookmarks.needs_tldr(Bookmark(tweet_id="1", text="x", links="https://t.co/a"))


@pytest.fixture
def calls(monkeypatch):
    log = []
    monkeypatch.setattr(telegram, "send_message",
                        lambda tok, chat, text, reply_markup=None, silent=False:
                        log.append(("send", text, reply_markup)) or True)
    monkeypatch.setattr(telegram, "answer_callback", lambda tok, cid, text: log.append(("toast", text)))
    monkeypatch.setattr(telegram, "edit_reply_markup",
                        lambda tok, chat, mid, kb: log.append(("edit", mid, kb)))
    return log


def test_press_updates_state_and_buttons(db, calls):
    _seed(1)
    cq = {"id": "c1", "data": "bm:r:1", "message": {"message_id": 9, "chat": {"id": 42}}}
    bookmarks.handle_press("tok", "42", cq)
    assert _rows(db)["1"].state == "read"
    assert calls[0] == ("toast", "✅ Nice — marked read")
    assert calls[1][0] == "edit" and calls[1][2]["inline_keyboard"][-1][0]["callback_data"] == "bm:u:1"
    # another chat can't touch it
    bookmarks.handle_press("tok", "42", {"id": "c2", "data": "bm:d:1", "message": {"chat": {"id": 7}}})
    assert _rows(db)["1"].state == "read"


def test_bot_routes_bookmark_buttons(db, calls, monkeypatch):
    _seed(1)
    monkeypatch.setattr(bookmarks, "get_session", lambda: Session(db))
    monkeypatch.setattr(telegram, "poll_updates", lambda tok, offset=None, timeout=0: [
        {"update_id": 5, "callback_query": {"id": "c", "data": "bm:d:1",
                                            "message": {"message_id": 3, "chat": {"id": 42}}}}])
    assert bot.poll_once("tok", "42", timeout=0) == 1
    assert _rows(db)["1"].state == "dropped"


def test_drip_sends_from_saved_pile_when_x_is_unreachable(db, calls, monkeypatch):
    from config import settings as env
    from pipeline import locks

    _seed(5)
    monkeypatch.setattr(env, "telegram_bot_token", "tok")
    monkeypatch.setattr(env, "telegram_chat_id", "42")
    monkeypatch.setattr(locks, "acquire", lambda *a, **k: True)
    monkeypatch.setattr(locks, "release", lambda: None)

    def boom(*a):
        raise RuntimeError("logged out")
    monkeypatch.setattr(bookmarks, "_refresh", boom)
    monkeypatch.setattr(bookmarks, "_pick_and_expand", boom)
    monkeypatch.setattr(bookmarks, "score_pending", lambda model: (0, 0))
    monkeypatch.setattr(bookmarks, "enrich", lambda b, model: setattr(b, "tldr", f"tl;dr {b.tweet_id}"))

    res = bookmarks.run_drip()
    assert res["sent"] == 3 and not res["refreshed"] and "logged out" in res["reason"]
    header = calls[0][1]
    assert "3 for this morning" in header and "5 waiting" in header and "Couldn't check X" in header
    rows = _rows(db)
    assert {t for t, b in rows.items() if b.state == "shown"} == {"5", "4", "3"}
    assert rows["5"].tldr == "tl;dr 5"
    # the next run doesn't repeat them
    assert [b.tweet_id for b in bookmarks.choose(3)] == ["2", "1"]


def test_drip_with_empty_pile_sends_nothing(db, calls, monkeypatch):
    from config import settings as env
    from pipeline import locks

    monkeypatch.setattr(env, "telegram_bot_token", "tok")
    monkeypatch.setattr(env, "telegram_chat_id", "42")
    monkeypatch.setattr(locks, "acquire", lambda *a, **k: False)
    res = bookmarks.run_drip()
    assert res["sent"] == 0 and res["reason"] == "no bookmarks waiting" and calls == []


def test_ranking_scores_pile_and_archives_only_old_low_scorers(db, monkeypatch):
    from db.models import Topic

    old = TweetItem(tweet_id="1", handle="a", text="old meme", created_at="2025-01-01T00:00:00Z")
    good = TweetItem(tweet_id="2", handle="a", text="deep dive", created_at="2025-01-01T00:00:00Z")
    fresh = TweetItem(tweet_id="3", handle="a", text="fresh meh", created_at="2026-12-15T00:00:00Z")
    garbled = TweetItem(tweet_id="4", handle="a", text="?", created_at="2025-01-01T00:00:00Z")
    bookmarks.save_new([garbled, fresh, good, old])
    with Session(db) as s:
        s.add(Topic(name="AI chips"))
        s.commit()
    prompts = []

    def fake_chat(model, system, prompt, temperature=0.2):
        prompts.append((system, prompt))
        order = [line.split("@a: ")[1] for line in prompt.splitlines() if "@a: " in line]
        score = {"old meme": 1, "deep dive": 9, "fresh meh": 2}
        return {"scores": [{"i": i, "s": score[t]} for i, t in enumerate(order) if t in score]}
    monkeypatch.setattr(bookmarks, "_chat_json", fake_chat)

    assert bookmarks.score_pending("m", now=NOW) == (3, 1)
    r = _rows(db)
    assert r["1"].state == "archived" and r["1"].worth == 1.0
    assert r["2"].state == "new" and r["2"].worth == 9.0
    assert r["3"].state == "new" and r["3"].worth == 2.0      # a recent save is never archived
    assert r["4"].worth is None                               # model skipped it: retried next run
    system, prompt = prompts[0]
    assert "AI chips" in system and "months ago" in prompt and "days ago" in prompt
    assert bookmarks.score_pending("m", now=NOW) == (0, 0)   # only the unscored one is retried


def test_chat_json_sizes_for_dense_text_and_retries_a_cut_off_reply(monkeypatch):
    import ollama

    calls = []

    class FakeClient:
        def __init__(self, host=None):
            pass

        def chat(self, model, messages, format, options):
            calls.append(options["num_ctx"])
            if len(calls) == 1:
                return {"message": {"content": '{"scores": [{"i": 0'}, "done_reason": "length"}
            return {"message": {"content": '{"scores": []}'}, "done_reason": "stop"}
    monkeypatch.setattr(ollama, "Client", FakeClient)
    assert bookmarks._window("x" * 8886) == 8192          # ~2 chars/token, not 4
    assert bookmarks._chat_json("m", "s" * 1400, "p" * 7486) == {"scores": []}
    assert calls == [8192, 16384]
