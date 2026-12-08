"""Collection health — warn (Telegram, else email) when scraping quietly stops working.

The common failure is silent: X cookies expire or X throttles the session, collection keeps
"running", and the evening digest just gets thinner. So after every collect we look at the
recent run of collect jobs and flag two patterns:

  * hard failure — `_ERROR_STREAK` collects in a row ended in an error (logged out, browser crash);
  * soft failure — `_EMPTY_STREAK` collects in a row finished "ok" but scraped nothing new.
    A single empty collect is normal (a quiet two hours); several in a row across ~6 h of a
    171-account follow list is not.

The check is stateless and fires once per incident: it alerts when a streak *reaches* its
threshold (not on every collect after that), and sends a single "recovered" note on the first
good collect after an alerted streak.
"""
from __future__ import annotations

from timeutil import utcnow
import logging
import smtplib
import ssl
from email.mime.text import MIMEText

from sqlmodel import select

from config import settings
from datetime import datetime, timedelta

from sqlalchemy import case
from sqlmodel import func

from db.models import ExcludedAccount, FollowedAccount, JobRun, QuietAlert, RawTweet
from db.session import get_session

logger = logging.getLogger("health")

_ERROR_STREAK = 2
_EMPTY_STREAK = 3
_LOOKBACK = 20


def _is_error(r: JobRun) -> bool:
    return r.status == "error"


def _is_bad(r: JobRun) -> bool:
    return r.status == "error" or (r.status == "ok" and (r.primary_count or 0) == 0)


def _alert_point(streak: list[JobRun]) -> int | None:
    """Index (oldest-first) at which this bad streak first warranted an alert, or None.

    Fires at the first point where the last `_ERROR_STREAK` collects all errored, or the streak
    (errors and empties mixed) reaches `_EMPTY_STREAK`.
    """
    errs = 0
    for i, r in enumerate(streak):
        errs = errs + 1 if _is_error(r) else 0
        if errs >= _ERROR_STREAK or i + 1 >= _EMPTY_STREAK:
            return i
    return None


def _bad_streak(rows: list[JobRun]) -> list[JobRun]:
    """The run of consecutive bad collects at the head of `rows` (newest-first), oldest-first."""
    out = []
    for r in rows:
        if not _is_bad(r):
            break
        out.append(r)
    return out[::-1]


def evaluate(rows: list[JobRun]) -> tuple[str, str] | None:
    """Given finished ('ok'/'error') collect jobs newest-first, return (kind, message) or None.

    kind is 'error' | 'empty' | 'recovered'. Fires once per incident: only when the alert
    point of the current bad streak is the newest collect.
    """
    if not rows:
        return None
    latest = rows[0]

    if _is_bad(latest):
        streak = _bad_streak(rows)
        if _alert_point(streak) != len(streak) - 1:
            return None
        if _is_error(latest) and _is_error(streak[-2] if len(streak) > 1 else latest):
            n = 0
            for r in reversed(streak):
                if not _is_error(r):
                    break
                n += 1
            return "error", (
                f"⚠️ Twitter collection has failed {n} times in a row.\n"
                f"Last error: {(latest.error or 'unknown')[:300]}\n"
                "If it mentions being logged out, re-import your X cookies (Session page or "
                "`python main.py import-profile`)."
            )
        return "empty", (
            f"⚠️ The last {len(streak)} Twitter collections found no new tweets"
            f"{' or failed' if any(map(_is_error, streak)) else ''}.\n"
            "That usually means the X session expired or is being throttled. Check the Session "
            "page, and re-import your X cookies if the session test fails."
        )

    # Recovery: this collect is good, and the bad streak just before it had triggered an alert.
    if _alert_point(_bad_streak(rows[1:])) is not None:
        return "recovered", (f"✅ Twitter collection is working again "
                             f"({latest.primary_count} new tweets this run).")
    return None


def notify(text: str) -> bool:
    """Send an operational alert via Telegram if configured, otherwise email. Never raises."""
    try:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            from agents import telegram
            import html
            return telegram.send_message(settings.telegram_bot_token, settings.telegram_chat_id,
                                         html.escape(text, quote=False))
        if settings.smtp_user and settings.smtp_password and settings.email_to:
            msg = MIMEText(text)
            msg["Subject"] = "Twitter digest: " + text.splitlines()[0].lstrip("⚠️✅ ")[:80]
            msg["From"] = settings.email_from or settings.smtp_user
            msg["To"] = settings.email_to
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
                server.starttls(context=ssl.create_default_context())
                server.login(settings.smtp_user, settings.smtp_password)
                server.sendmail(msg["From"], [settings.email_to], msg.as_string())
            return True
        logger.warning("No Telegram or SMTP configured; alert not sent: %s", text)
    except Exception:
        logger.exception("Failed to send health alert")
    return False


def check_collection() -> str | None:
    """Run after each collect. Sends an alert if warranted; returns its kind (for logs/tests)."""
    with get_session() as s:
        rows = s.exec(select(JobRun)
                      .where(JobRun.job == "collect", JobRun.status.in_(("ok", "error")))
                      .order_by(JobRun.started_at.desc()).limit(_LOOKBACK)).all()
    verdict = evaluate(list(rows))
    if verdict is None:
        return None
    kind, text = verdict
    log = logger.info if kind == "recovered" else logger.warning
    log("Collection health: %s", text.splitlines()[0])
    notify(text)
    return kind


# ---------------------------------------------------------------- per-account silence
# Collection can "succeed" while one account's posts stop arriving (X hid them from the tab we
# read: @KobeissiLetter fell from ~100/week to ~10 for months, unnoticed). Compare each followed
# account's last week with its own usual volume.
_QUIET_MIN_WEEKLY = 10     # only judge accounts that normally post at least this much
_QUIET_RATIO = 0.3         # flag below this fraction of the usual weekly volume
_RECOVER_RATIO = 0.6       # clear the flag once back above this
_REALERT_DAYS = 7


def quiet_accounts(now: datetime | None = None) -> list[dict]:
    """Followed accounts whose last 7 days fell well below their prior 4-week weekly average."""
    now = now or utcnow()
    week, base_start = now - timedelta(days=7), now - timedelta(days=35)
    with get_session() as s:
        followed = {r.handle.lower(): r.handle for r in s.exec(select(FollowedAccount)
                    .where(FollowedAccount.last_seen >= now - timedelta(days=3))).all()}
        excluded = {h.lower() for h in s.exec(select(ExcludedAccount.handle)).all()}
        rows = s.exec(select(func.lower(RawTweet.handle),
                             func.sum(case((RawTweet.created_at >= week, 1), else_=0)),
                             func.sum(case((RawTweet.created_at < week, 1), else_=0)))
                      .where(RawTweet.created_at >= base_start, RawTweet.is_retweet == False)  # noqa: E712
                      .group_by(func.lower(RawTweet.handle))).all()
    out = []
    for h, recent, base in rows:
        if h not in followed or h in excluded:
            continue
        weekly = (base or 0) / 4
        out.append({"handle": followed[h], "recent": recent or 0, "usual": round(weekly, 1),
                    "quiet": weekly >= _QUIET_MIN_WEEKLY and (recent or 0) < _QUIET_RATIO * weekly,
                    "recovered": (recent or 0) >= _RECOVER_RATIO * weekly})
    return out


def check_quiet_accounts(now: datetime | None = None) -> list[str]:
    """Daily: alert on newly quiet accounts (each at most weekly); clear recovered ones."""
    now = now or utcnow()
    stats = quiet_accounts(now)
    newly: list[dict] = []
    with get_session() as s:
        alerts = {a.handle.lower(): a for a in s.exec(select(QuietAlert)).all()}
        for a in stats:
            prior = alerts.get(a["handle"].lower())
            if a["quiet"]:
                if prior is None or prior.alerted_at < now - timedelta(days=_REALERT_DAYS):
                    row = prior or QuietAlert(handle=a["handle"])
                    row.alerted_at = now
                    s.add(row)
                    newly.append(a)
            elif prior is not None and a["recovered"]:
                s.delete(prior)
        s.commit()
    if newly:
        lines = [f"@{a['handle']}: {a['recent']} saved this week, usually ~{a['usual']:g}/week"
                 for a in sorted(newly, key=lambda a: a["usual"], reverse=True)]
        notify("📉 These accounts went quiet in your archive:\n" + "\n".join(lines) +
               "\nIf they're still posting on X, collection is missing them — check with /who.")
        logger.warning("Quiet accounts: %s", ", ".join(a["handle"] for a in newly))
    return [a["handle"] for a in newly]
