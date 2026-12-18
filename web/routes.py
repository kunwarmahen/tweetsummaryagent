"""HTTP routes for the config UI."""
from __future__ import annotations

from timeutil import utcnow
from datetime import datetime, timezone as _dt_timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from fastapi import APIRouter, BackgroundTasks, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import func, select

import pipeline
import scheduler
from db.models import (AccountSetting, AppSettings, ClusteringMethod, DigestRun,
                       DigestStyle, ExcludedAccount, JobRun, RawTweet, ThreadMode,
                       Topic, Tweet)
from db.session import get_session, get_settings

_TEMPLATES = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES))
router = APIRouter()

is_running = pipeline.is_running


def _valid_tz(name: str) -> str:
    """Keep only a real IANA timezone; otherwise leave the schedule on UTC."""
    name = (name or "").strip()
    try:
        ZoneInfo(name)
        return name
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"


# Display timezone for rendering stored (UTC) timestamps in the UI. Cached so templates
# don't hit the DB per row; refreshed whenever settings are saved.
_display_tz_name: str | None = None


def _display_tz() -> ZoneInfo:
    global _display_tz_name
    if _display_tz_name is None:
        with get_session() as s:
            _display_tz_name = get_settings(s).timezone
    try:
        return ZoneInfo(_display_tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def localtime(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M %Z") -> str:
    """Jinja filter: render a stored (naive = UTC) datetime in the configured timezone."""
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt_timezone.utc)
    return dt.astimezone(_display_tz()).strftime(fmt)


templates.env.filters["localtime"] = localtime


# ---------------------------------------------------------------- Dashboard
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    from agents import analytics

    from db.models import RunStatus
    with get_session() as s:
        cfg = get_settings(s)
        draft = s.exec(
            select(DigestRun).where(DigestRun.status == RunStatus.draft)
            .order_by(DigestRun.id.desc())
        ).first()
        last_run = s.exec(
            select(DigestRun).where(DigestRun.status != RunStatus.draft)
            .order_by(DigestRun.id.desc())
        ).first()
        run_count = s.exec(select(func.count(DigestRun.id))).one()
        tweet_count = s.exec(select(func.count(Tweet.id))).one()
        raw_count = s.exec(select(func.count(RawTweet.id))).one()
        excluded_count = s.exec(select(func.count(ExcludedAccount.id))).one()
        spark = analytics.daily_series(s, days=14)
        trending = analytics.trending_themes(s, days=7, limit=3)
    from agents import feedback
    fb = feedback.stats()
    sparkline = {"labels": [d.date for d in spark], "tweets": [d.tweet_count for d in spark]}
    return templates.TemplateResponse(request, "index.html", {
        "cfg": cfg, "last_run": last_run, "draft": draft,
        "run_count": run_count, "tweet_count": tweet_count, "raw_count": raw_count,
        "excluded_count": excluded_count, "running": is_running(),
        "sparkline": sparkline, "trending": trending, "fb": fb,
    })


@router.post("/run-now")
def run_now(background_tasks: BackgroundTasks):
    if not is_running():
        background_tasks.add_task(pipeline.run_guarded)
    return RedirectResponse("/runs", status_code=303)


@router.post("/collect-now")
def collect_now(background_tasks: BackgroundTasks, deep: str = Form("")):
    """Phase 1: scrape new tweets into the archive. deep=1 → catch-up scan without early stop."""
    if not is_running():
        background_tasks.add_task(pipeline.collect_guarded, trigger="manual", deep=bool(deep))
    return RedirectResponse("/", status_code=303)


@router.post("/refresh-now")
def refresh_now(background_tasks: BackgroundTasks):
    """Phase 2: rebuild the live draft digest (no delivery)."""
    if not is_running():
        background_tasks.add_task(pipeline.refresh_draft_guarded, trigger="manual")
    return RedirectResponse("/", status_code=303)


@router.post("/deliver-now")
def deliver_now(background_tasks: BackgroundTasks):
    """Phase 3: finalize + send the day's digest."""
    if not is_running():
        background_tasks.add_task(pipeline.deliver_guarded)
    return RedirectResponse("/runs", status_code=303)


# ---------------------------------------------------------------- Session / auth
@router.get("/session", response_class=HTMLResponse)
def session_page(request: Request, imported: int | None = None, error: str | None = None):
    from agents import session as sess

    return templates.TemplateResponse(request, "session.html", {
        "summary": sess.summary(), "status": sess.last_status(),
        "checking": sess.is_checking(), "running": is_running(),
        "imported": imported, "error": error,
    })


@router.post("/session/import-cookies")
async def import_cookies(file: UploadFile = File(...), fmt: str = Form("auto")):
    """Import an X session from an uploaded browser-cookie export (no keyring needed)."""
    from agents import cookies

    raw = await file.read()
    try:
        text = raw.decode("utf-8", "replace")
        n = cookies.import_cookies_text(text, fmt=fmt)
    except (ValueError, OSError) as e:
        return RedirectResponse(f"/session?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/session?imported={n}", status_code=303)


@router.post("/session/test")
def session_test(background_tasks: BackgroundTasks):
    from agents import session as sess

    if not sess.is_checking() and not is_running():
        background_tasks.add_task(sess.check_guarded)
    return RedirectResponse("/session", status_code=303)


@router.post("/runs/{run_id}/resume")
def resume_run(run_id: int, background_tasks: BackgroundTasks):
    if not is_running():
        background_tasks.add_task(pipeline.resume_guarded, run_id)
    return RedirectResponse("/runs", status_code=303)


@router.post("/runs/{run_id}/delete")
def delete_run(run_id: int):
    try:
        pipeline.delete_run(run_id)
    except RuntimeError:
        pass  # run in progress — ignore and refresh
    return RedirectResponse("/runs", status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(run_id: int, request: Request):
    from state import load_latest_snapshot

    with get_session() as s:
        row = s.get(DigestRun, run_id)
        topics = [t.name for t in s.exec(select(Topic).order_by(Topic.name)).all()]
        accounts = s.exec(
            select(RawTweet.handle, func.count(RawTweet.id))
            .where(RawTweet.run_id == run_id)
            .group_by(RawTweet.handle).order_by(func.count(RawTweet.id).desc())
        ).all()
    if row is None:
        return HTMLResponse("<p>Run not found.</p>", status_code=404)

    # Theme titles/summaries from the furthest snapshot (if still on disk).
    snap = load_latest_snapshot(pipeline.settings.data_dir, run_id)
    themes = snap[0].themes if snap else []

    return templates.TemplateResponse(request, "run_detail.html", {
        "run": row, "themes": themes, "accounts": accounts,
        "replayable": pipeline.is_replayable(run_id), "running": is_running(),
        "styles": [s.value for s in DigestStyle],
        "methods": [m.value for m in ClusteringMethod],
        "current_topics": ", ".join(topics),
    })


@router.post("/runs/{run_id}/rerun")
def rerun_run(run_id: int, background_tasks: BackgroundTasks,
              digest_style: str = Form(...), clustering_method: str = Form(...),
              ollama_model: str = Form(...), similarity_threshold: float = Form(0.55),
              topics: str = Form(""), deliver: str = Form(None)):
    overrides = {
        "digest_style": DigestStyle(digest_style),
        "clustering_method": ClusteringMethod(clustering_method),
        "ollama_model": ollama_model.strip(),
        "similarity_threshold": max(0.0, min(1.0, similarity_threshold)),
        "topics_override": [t.strip() for t in topics.split(",") if t.strip()],
    }
    if not is_running():
        background_tasks.add_task(pipeline.replay_guarded, run_id, overrides, deliver is not None)
    return RedirectResponse("/runs", status_code=303)


# ---------------------------------------------------------------- Trends
@router.get("/trends", response_class=HTMLResponse)
def trends(request: Request):
    from agents import analytics

    with get_session() as s:
        series = analytics.daily_series(s, days=30)
        leaders = analytics.account_leaderboard(s, days=7)
        tops = analytics.top_tweets(s, days=7)
        trending = analytics.trending_themes(s, days=7)
        meta = analytics.latest_meta_digest(s)
    chart = {
        "labels": [d.date for d in series],
        "tweets": [d.tweet_count for d in series],
        "engagement": [d.engagement for d in series],
        "accounts": [d.account_count for d in series],
    }
    return templates.TemplateResponse(request, "trends.html", {
        "chart": chart, "leaders": leaders, "tops": tops, "trending": trending,
        "meta": meta, "meta_running": analytics.is_meta_running(),
        "has_data": bool(series), "running": is_running(),
    })


@router.post("/trends/meta-digest")
def regenerate_meta_digest(background_tasks: BackgroundTasks):
    from agents import analytics
    if not analytics.is_meta_running():
        background_tasks.add_task(analytics.generate_meta_digest_guarded, 7)
    return RedirectResponse("/trends", status_code=303)


@router.post("/trends/rebuild")
def rebuild_trends(background_tasks: BackgroundTasks, themes: str = Form(None)):
    """Rebuild materialized trend tables from the archive (daily_stats, and themes unless skipped)."""
    from agents import analytics

    def _rebuild(with_themes: bool):
        try:
            analytics.recompute_daily_stats()
            if with_themes:
                analytics.rebuild_theme_history()
        except Exception:
            pass  # best-effort; needs Ollama for theme embeddings

    if not is_running():
        background_tasks.add_task(_rebuild, themes is not None)
    return RedirectResponse("/trends", status_code=303)


# ---------------------------------------------------------------- Maintenance
@router.post("/maintenance/archive-backfill")
def archive_backfill(background_tasks: BackgroundTasks):
    background_tasks.add_task(pipeline.backfill_raw_archive)
    return RedirectResponse("/settings", status_code=303)


@router.post("/maintenance/backfill-snapshots")
def backfill_snapshots():
    """Register on-disk interim digest snapshots that predate per-cycle logging."""
    pipeline.backfill_job_runs()
    return RedirectResponse("/activity", status_code=303)


@router.post("/maintenance/reset-runs")
def reset_runs_route():
    """Wipe ALL run data (keeps settings/accounts/topics). Backs up the DB first."""
    try:
        pipeline.reset_runs(backup=True)
    except RuntimeError:
        pass  # a run is in progress — ignore and refresh
    return RedirectResponse("/runs", status_code=303)


@router.post("/maintenance/telegram/chatid")
def telegram_chatid():
    from agents import telegram
    from config import settings as cfg

    if not cfg.telegram_bot_token:
        return RedirectResponse(f"/settings?tg={quote('Set TELEGRAM_BOT_TOKEN in .env first.')}",
                                status_code=303)
    seen = {}
    try:
        for u in telegram.get_updates(cfg.telegram_bot_token):
            chat = (u.get("message") or u.get("channel_post") or {}).get("chat", {})
            if chat.get("id") is not None:
                seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name", "")
    except Exception as e:
        return RedirectResponse(f"/settings?tg={quote(f'Lookup failed: {e}')}", status_code=303)
    if not seen:
        msg = "No chats found — message your bot in Telegram, then retry."
    else:
        msg = "Chat id(s): " + "; ".join(f"{cid} ({name})" for cid, name in seen.items())
    return RedirectResponse(f"/settings?tg={quote(msg)}", status_code=303)


@router.post("/maintenance/telegram/test")
def telegram_test():
    from agents import telegram
    from config import settings as cfg

    if not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        msg = "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first."
    else:
        ok = telegram.send_message(cfg.telegram_bot_token, cfg.telegram_chat_id,
                                   "✅ <b>Twitter Summary Agent</b> Telegram test message.")
        msg = "Test message sent ✓" if ok else "Send failed — check token/chat id (see logs)."
    return RedirectResponse(f"/settings?tg={quote(msg)}", status_code=303)


# ---------------------------------------------------------------- Accounts
@router.get("/accounts", response_class=HTMLResponse)
def accounts(request: Request):
    with get_session() as s:
        cfg = get_settings(s)
        default_max = cfg.max_tweets_per_account
        excluded = s.exec(select(ExcludedAccount).order_by(ExcludedAccount.handle)).all()
        excluded_handles = {e.handle.lower() for e in excluded}
        limits = s.exec(select(AccountSetting).order_by(AccountSetting.handle)).all()
        seen = s.exec(
            select(Tweet.handle, func.count(Tweet.id))
            .group_by(Tweet.handle).order_by(func.count(Tweet.id).desc())
        ).all()
    seen = [(h, n) for (h, n) in seen if h.lower() not in excluded_handles]
    important = [l for l in limits if l.important]
    important_handles = {l.handle.lower() for l in important}
    from agents.priority import PALETTE
    return templates.TemplateResponse(request, "accounts.html", {
        "excluded": excluded, "seen": seen,
        "limits": limits, "default_max": default_max,
        "important": important, "important_handles": important_handles, "palette": PALETTE,
    })


@router.post("/accounts/limit")
def set_account_limit(handle: str = Form(...), max_tweets: int = Form(...)):
    handle = handle.strip().lstrip("@")
    max_tweets = max(1, max_tweets)
    if handle:
        with get_session() as s:
            row = s.exec(select(AccountSetting).where(AccountSetting.handle == handle)).first()
            if row:
                row.max_tweets = max_tweets
            else:
                row = AccountSetting(handle=handle, max_tweets=max_tweets)
            s.add(row)
            s.commit()
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/limit/{limit_id}/delete")
def remove_account_limit(limit_id: int):
    with get_session() as s:
        row = s.get(AccountSetting, limit_id)
        if row:
            s.delete(row)
            s.commit()
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/important")
def mark_important(handle: str = Form(...)):
    from agents.priority import mark_important as _mark
    _mark(handle)
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/important/{acc_id}/color")
def set_important_color(acc_id: int, color: str = Form(...)):
    with get_session() as s:
        row = s.get(AccountSetting, acc_id)
        if row and color.strip():
            row.color = color.strip()
            s.add(row)
            s.commit()
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/important/{acc_id}/unset")
def unset_important(acc_id: int):
    with get_session() as s:
        row = s.get(AccountSetting, acc_id)
        if row:
            row.important = False
            s.add(row)
            s.commit()
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/exclude")
def add_exclude(handle: str = Form(...), note: str = Form("")):
    from agents.priority import exclude_account
    exclude_account(handle, note)
    return RedirectResponse("/accounts", status_code=303)


@router.post("/accounts/exclude/{exc_id}/delete")
def remove_exclude(exc_id: int):
    with get_session() as s:
        row = s.get(ExcludedAccount, exc_id)
        if row:
            s.delete(row)
            s.commit()
    return RedirectResponse("/accounts", status_code=303)


# ---------------------------------------------------------------- Topics
@router.post("/topics/add")
def add_topic(name: str = Form(...)):
    name = name.strip()
    if name:
        with get_session() as s:
            exists = s.exec(select(Topic).where(Topic.name == name)).first()
            if not exists:
                s.add(Topic(name=name))
                s.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/topics/{topic_id}/delete")
def remove_topic(topic_id: int):
    with get_session() as s:
        row = s.get(Topic, topic_id)
        if row:
            s.delete(row)
            s.commit()
    return RedirectResponse("/settings", status_code=303)


# ---------------------------------------------------------------- Settings
@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, tg: str | None = None):
    from config import settings as boot

    with get_session() as s:
        cfg = get_settings(s)
        topics = s.exec(select(Topic).order_by(Topic.name)).all()
    return templates.TemplateResponse(request, "settings.html", {
        "cfg": cfg, "topics": topics,
        "styles": [st.value for st in DigestStyle],
        "methods": [m.value for m in ClusteringMethod],
        "thread_modes": [m.value for m in ThreadMode],
        "tg_msg": tg,
        "tg_token_set": bool(boot.telegram_bot_token),
        "tg_chat_set": bool(boot.telegram_chat_id),
        "running": is_running(),
        "timezones": sorted(available_timezones()),
    })


@router.post("/settings")
def save_settings(
    schedule_hour: int = Form(...),
    schedule_minute: int = Form(...),
    timezone: str = Form("America/New_York"),
    time_window_hours: int = Form(...),
    max_tweets_per_account: int = Form(...),
    max_themes: int = Form(...),
    ollama_model: str = Form(...),
    digest_style: str = Form(...),
    clustering_method: str = Form("llm"),
    embedding_model: str = Form("nomic-embed-text"),
    similarity_threshold: float = Form(0.55),
    exclude_keywords: str = Form(""),
    thread_mode: str = Form("reply"),
    thread_gap_minutes: int = Form(10),
    collection_interval_hours: int = Form(3),
    process_interval_hours: int = Form(4),
    schedule_enabled: str = Form(None),
    collection_enabled: str = Form(None),
    process_enabled: str = Form(None),
    include_retweets: str = Form(None),
    stitch_threads: str = Form(None),
    instant_alerts: str = Form(None),
    instant_alert_threshold: float = Form(9.0),
    bookmark_drip_enabled: str = Form(None),
    bookmark_drip_hour: int = Form(7),
    bookmark_drip_minute: int = Form(30),
    bookmark_drip_count: int = Form(3),
    bookmark_unbookmark_on_x: str = Form(None),
):
    with get_session() as s:
        cfg = get_settings(s)
        cfg.schedule_hour = max(0, min(23, schedule_hour))
        cfg.schedule_minute = max(0, min(59, schedule_minute))
        cfg.timezone = _valid_tz(timezone)
        global _display_tz_name
        _display_tz_name = cfg.timezone
        cfg.collection_interval_hours = max(1, collection_interval_hours)
        cfg.process_interval_hours = max(1, process_interval_hours)
        cfg.collection_enabled = collection_enabled is not None
        cfg.process_enabled = process_enabled is not None
        cfg.time_window_hours = max(1, time_window_hours)
        cfg.max_tweets_per_account = max(1, max_tweets_per_account)
        cfg.max_themes = max(1, max_themes)
        cfg.ollama_model = ollama_model.strip()
        cfg.digest_style = DigestStyle(digest_style)
        cfg.clustering_method = ClusteringMethod(clustering_method)
        cfg.embedding_model = embedding_model.strip() or "nomic-embed-text"
        cfg.similarity_threshold = max(0.0, min(1.0, similarity_threshold))
        cfg.exclude_keywords = exclude_keywords.strip()
        cfg.schedule_enabled = schedule_enabled is not None
        cfg.include_retweets = include_retweets is not None
        cfg.stitch_threads = stitch_threads is not None
        cfg.thread_mode = ThreadMode(thread_mode)
        cfg.thread_gap_minutes = max(1, thread_gap_minutes)
        cfg.instant_alerts = instant_alerts is not None
        cfg.instant_alert_threshold = max(0.0, min(10.0, instant_alert_threshold))
        cfg.bookmark_drip_enabled = bookmark_drip_enabled is not None
        cfg.bookmark_drip_hour = max(0, min(23, bookmark_drip_hour))
        cfg.bookmark_drip_minute = max(0, min(59, bookmark_drip_minute))
        cfg.bookmark_drip_count = max(1, min(10, bookmark_drip_count))
        cfg.bookmark_unbookmark_on_x = bookmark_unbookmark_on_x is not None
        cfg.updated_at = utcnow()
        s.add(cfg)
        s.commit()
    import scheduler
    scheduler.reschedule()   # apply schedule changes live
    return RedirectResponse("/settings", status_code=303)


# ---------------------------------------------------------------- Bookmarks
def _back(back: str) -> RedirectResponse:
    # only ever redirect within this page
    return RedirectResponse(back if back.startswith("/bookmarks") else "/bookmarks", status_code=303)


@router.get("/bookmarks", response_class=HTMLResponse)
def bookmarks_page(request: Request, tab: str = "waiting", q: str = "", page: int = 1, msg: str = "",
                   kind: str = ""):
    from agents import bookmarks as bm

    tab = tab if tab in bm.TABS else "waiting"
    kind = kind if kind in bm.KINDS or kind == "none" else ""
    rows, total = bm.listing(tab, q, page, kind)
    with get_session() as s:
        cfg = get_settings(s)
    return templates.TemplateResponse(request, "bookmarks.html", {
        "active": "bookmarks", "tab": tab, "q": q, "page": max(1, page), "rows": rows, "total": total,
        "pages": max(1, -(-total // bm.PAGE_SIZE)), "counts": bm.counts(), "cfg": cfg, "msg": msg,
        "brief": bm.latest_brief(), "minutes": bm.read_minutes, "kind": kind, "kinds": bm.KINDS,
        "kind_counts": bm.kind_counts(tab), "back": str(request.url.path) +
        (f"?{request.url.query}" if request.url.query else ""),
    })


@router.post("/bookmarks/{tweet_id}/state")
def bookmark_state(tweet_id: str, state: str = Form(...), back: str = Form("/bookmarks")):
    from agents import bookmarks as bm
    bm.set_state(tweet_id, state)
    return _back(back)


@router.post("/bookmarks/{tweet_id}/kind")
def bookmark_kind(tweet_id: str, kind: str = Form(...), back: str = Form("/bookmarks")):
    from agents import bookmarks as bm
    bm.set_kind(tweet_id, kind)
    return _back(back)


@router.post("/bookmarks/{tweet_id}/worth")
def bookmark_worth(tweet_id: str, worth: float = Form(...), back: str = Form("/bookmarks")):
    from agents import bookmarks as bm
    bm.set_worth(tweet_id, worth)
    return _back(back)


@router.post("/bookmarks/{tweet_id}/send")
def bookmark_send(tweet_id: str, background_tasks: BackgroundTasks, back: str = Form("/bookmarks")):
    from agents import bookmarks as bm
    background_tasks.add_task(bm.send_one, tweet_id)
    sep = "&" if "?" in back else "?"
    return _back(f"{back}{sep}msg=sent")


@router.post("/bookmarks/drip")
def bookmark_drip(background_tasks: BackgroundTasks):
    from agents import bookmarks as bm
    background_tasks.add_task(bm.run_drip, morning=False)
    return _back("/bookmarks?msg=drip")


@router.post("/bookmarks/brief")
def bookmark_brief(background_tasks: BackgroundTasks):
    from agents import bookmarks as bm
    background_tasks.add_task(bm.weekly_brief)
    return _back("/bookmarks?msg=brief")


# ---------------------------------------------------------------- Runs
@router.get("/runs", response_class=HTMLResponse)
def runs(request: Request):
    with get_session() as s:
        rows = s.exec(select(DigestRun).order_by(DigestRun.id.desc())).all()
    return templates.TemplateResponse(request, "runs.html", {
        "runs": rows, "running": is_running(),
    })


@router.get("/activity", response_class=HTMLResponse)
def activity(request: Request):
    """History + next-run times for the background schedules (collection & processing)."""
    with get_session() as s:
        rows = s.exec(
            select(JobRun).order_by(JobRun.started_at.desc()).limit(200)
        ).all()
    nxt = scheduler.next_run_times()
    return templates.TemplateResponse(request, "activity.html", {
        "jobs": rows, "running": is_running(),
        "next_collect": nxt.get(scheduler.JOB_ID_COLLECT),
        "next_process": nxt.get(scheduler.JOB_ID_PROCESS),
    })


_FEEDBACK_SCRIPT = """
<style>
.fb-bar{display:inline-flex;gap:6px;margin-top:6px}
.fb-bar button{border:1px solid #cfd9de;background:#fff;border-radius:999px;padding:2px 10px;
  font-size:13px;cursor:pointer;color:#536471}
.fb-bar button.on{background:#e8f5fd;border-color:#1d9bf0;color:#0f1419}
</style>
<script>
(function(){
  const votes = __VOTES__;
  function bar(el){
    const id = el.dataset.tweetId, skipped = el.dataset.skipped === "1";
    const wrap = document.createElement("div"); wrap.className = "fb-bar";
    const sides = skipped ? [[1,"👍 should've been picked"]] : [[1,"👍"],[-1,"👎"]];
    const btns = sides.map(([v,label]) => {
      const b = document.createElement("button"); b.type = "button"; b.textContent = label;
      b.title = v > 0 ? "More like this" : "Less like this";
      b.onclick = async () => {
        const next = votes[id] === v ? 0 : v;           // click the active side again to clear
        const r = await fetch("/feedback", {method:"POST", headers:{"Content-Type":"application/json"},
                              body: JSON.stringify({tweet_id:id, verdict:next})});
        if (r.ok) { votes[id] = next; paint(); }
      };
      b.dataset.v = v; return b;
    });
    function paint(){ btns.forEach(b => b.classList.toggle("on", votes[id] === +b.dataset.v)); }
    btns.forEach(b => wrap.appendChild(b)); paint(); el.appendChild(wrap);
  }
  document.querySelectorAll("[data-tweet-id]").forEach(bar);
})();
</script>
"""


def _with_feedback(html: str) -> str:
    """Add 👍/👎 buttons to a radar digest viewed in the UI (the emailed copy stays static)."""
    import json
    import re

    from agents import feedback

    ids = re.findall(r'data-tweet-id="([^"]+)"', html)
    if not ids:
        return html
    votes = json.dumps(feedback.verdicts(ids)).replace("</", "<\\/")
    script = _FEEDBACK_SCRIPT.replace("__VOTES__", votes)
    return html.replace("</body>", script + "</body>") if "</body>" in html else html + script


@router.post("/feedback")
async def post_feedback(request: Request):
    """Record a 👍/👎 from the web digest viewer. Body: {"tweet_id": "...", "verdict": 1|-1|0}."""
    from fastapi.responses import JSONResponse

    from agents import feedback

    try:
        body = await request.json()
        tweet_id, verdict = str(body["tweet_id"]), int(body["verdict"])
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False, "error": "bad request"}, status_code=400)
    if verdict not in (-1, 0, 1):
        return JSONResponse({"ok": False, "error": "verdict must be -1, 0 or 1"}, status_code=400)
    feedback.record(tweet_id, verdict, source="web")
    return JSONResponse({"ok": True})


@router.get("/digest/{run_id}", response_class=HTMLResponse)
def view_digest(run_id: int):
    with get_session() as s:
        row = s.get(DigestRun, run_id)
    if not row or not row.digest_path or not Path(row.digest_path).exists():
        return HTMLResponse("<p>Digest not found.</p>", status_code=404)
    return HTMLResponse(_with_feedback(Path(row.digest_path).read_text()))


@router.get("/activity/{job_id}/digest", response_class=HTMLResponse)
def view_job_digest(job_id: int):
    """Serve the interim digest snapshot a draft-refresh cycle rendered (frozen in time)."""
    with get_session() as s:
        row = s.get(JobRun, job_id)
    if not row or not row.digest_path:
        return HTMLResponse("<p>Digest not found.</p>", status_code=404)
    # Containment guard: only serve files under data/digests/ (paths come from our Reporter).
    base = (Path("data") / "digests").resolve()
    path = Path(row.digest_path).resolve()
    if base not in path.parents or not path.is_file():
        return HTMLResponse("<p>Digest not found.</p>", status_code=404)
    return HTMLResponse(_with_feedback(path.read_text()))
