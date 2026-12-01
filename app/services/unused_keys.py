"""API keys nobody uses any more: found, and in ``enforce`` replaced.

A key that has not authenticated for months is still a working credential:
in a settings file on a laptop that was handed on, in a script nobody runs,
in a shell history. Nothing in the gateway ends it: auth is an exact lookup,
and a key has no expiry. This job looks once a day for the keys of people
that have gone ``UNUSED_KEY_DAYS`` (90) without a use.

    UNUSED_KEY_MODE=off       (the default) nothing runs
    UNUSED_KEY_MODE=monitor   the admin page lists them; nothing is changed
    UNUSED_KEY_MODE=enforce   the gateway replaces the key itself

Replacing, not disabling (the owner's decision): the account stays as it
is, the old key stops working, and the person gets the new one where they
get any key, by signing in (the dashboard, or a terminal tool's
``POST /auth/api-key``). Nobody has to ask an admin for anything, and the
copies of the old key lying about are worth nothing.

What keeps it from replacing a key that is in use:

- "Unused" is the key's own last-use stamp (``users.api_key_last_used_at``,
  ``deps._record_key_use``), which every route a key can call writes. That
  stamp is a side effect that fails quietly, so it is not trusted alone: an
  account with requests of its own key in the usage record inside the window
  (``usage_rollup.aggregate``, requests an application sent for the person
  left out) is not touched, and the run says that the two disagree.
- At most ``UNUSED_KEY_MAX_PER_RUN`` (20) keys a run, the longest unused
  first; the rest wait for the next day. The first run after switching it on
  finds every key that was ever abandoned, which is a backlog, not an error,
  so unlike the leaver check it works through it instead of stopping.
- People only. A service account's key is listed for the admin and never
  replaced: a program that runs once a quarter would break, and nobody signs
  in as one to pick up a new key.
- A key the job issued and nobody has used yet is not replaced again
  (``users.api_key_replaced_at``): there is no old copy of it anywhere.

With ``UNUSED_KEY_MAIL=on`` (off by default, like the job itself: the
owner's decision) the person is also told by mail: one mail per replacement,
without the key, saying what happened and where the new key is. This module
only says who is waiting for it (``mail_due``) and keeps the claim; the mail
is written and sent by ``client_mail.send_due``, inside the mail job's
batches like every other mail to an account, so it never imports
``client_mail`` or ``mailer``.

Settings come from ``.env`` only. Nothing here is on the request path.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update
from sqlmodel import Session, select

from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ, local_today
from app.models.schema import ScheduledJob, User, issue_api_key, service_account_clause
from app.services import audit
from app.services.scheduler import Job, env_seconds
from app.services.usage_rollup import aggregate

MODES = ("off", "monitor", "enforce")
_ON = ("on", "true", "1", "yes")
JOB_NAME = "unused_keys"
DEFAULT_DAYS = 90
# Below this a typo (9 for 90) would replace the keys of people on holiday.
MIN_DAYS = 30
DEFAULT_MAX_PER_RUN = 20
DEFAULT_INTERVAL_S = 86400.0
# How many accounts the admin page names; it counts all of them.
LIST_LIMIT = 12

# A replacement is mailed about for this long. One that could not be mailed
# in that time (mail was not configured, or kept failing) is left to the
# dashboard's note: a mail weeks later would describe old news.
MAIL_WINDOW_DAYS = 7

# What an admin should read comes first in the summary
# (``scheduled_jobs.last_detail`` is cut at 500 characters).
ATTENTION = "needs a look: "
_PART_SEP = " | "


# ---------------------------------------------------------------------------
# Settings (.env only)
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        logger.warning("Invalid {}={!r} (a whole number, at least {}); using {}", name, raw, minimum, default)
        return default
    return value


def settings() -> dict[str, Any]:
    """Read from the environment on each call. A mode that is not one of
    ``MODES`` is ``off``: a typo never turns it on. A number of days that is
    not a whole number of at least ``MIN_DAYS`` is the default."""
    raw_mode = os.getenv("UNUSED_KEY_MODE", "").strip().lower()
    mode = raw_mode if raw_mode in MODES else "off"
    if raw_mode and raw_mode not in MODES:
        logger.warning("Invalid UNUSED_KEY_MODE={!r}; it stays off", raw_mode)
    return {
        "mode": mode,
        "days": _env_int("UNUSED_KEY_DAYS", DEFAULT_DAYS, MIN_DAYS),
        "max_per_run": _env_int("UNUSED_KEY_MAX_PER_RUN", DEFAULT_MAX_PER_RUN, 0),
        # Whether a person whose key was replaced is told by mail. Off
        # unless switched on: anything but a clear yes is off.
        "mail": os.getenv("UNUSED_KEY_MAIL", "").strip().lower() in _ON,
    }


def days() -> int:
    return settings()["days"]


# ---------------------------------------------------------------------------
# Which keys are unused
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cutoff(now: datetime | None = None, n_days: int | None = None) -> datetime:
    return (now or _utcnow()) - timedelta(days=days() if n_days is None else n_days)


def idle_clause(now: datetime | None = None, n_days: int | None = None):
    """A key unused since the cutoff: last use before it, or never used and
    issued before it (a key issued yesterday is not unused; one whose issue
    date is unknown predates the tracking). The admin tables' *Key unused*
    filter and the job are this one test; ``is_idle`` is its Python twin."""
    at = cutoff(now, n_days)
    used = User.api_key_last_used_at
    issued = User.api_key_created_at
    return (used < at) | (  # type: ignore[operator]
        used.is_(None) & (issued.is_(None) | (issued < at))  # type: ignore[union-attr,operator]
    )


def is_idle(user: User, now: datetime | None = None, n_days: int | None = None) -> bool:
    at = cutoff(now, n_days)
    if user.api_key_last_used_at is not None:
        return user.api_key_last_used_at < at
    return user.api_key_created_at is None or user.api_key_created_at < at


def idle_since(user: User) -> datetime | None:
    """When the key was last used, or issued if it never was; None when
    neither is known."""
    return user.api_key_last_used_at or user.api_key_created_at


def due_clause(now: datetime | None = None, n_days: int | None = None):
    """A person's key the job would replace: unused, on an account that
    works, and not a key the job itself issued that nobody has used yet.
    The Users table's ``key_due`` filter is this test."""
    waiting_to_be_picked_up = (
        User.api_key_replaced_at.is_not(None) & User.api_key_last_used_at.is_(None)  # type: ignore[union-attr]
    )
    return (
        idle_clause(now, n_days)
        & (User.is_disabled == False)  # noqa: E712
        & ~service_account_clause()
        & ~waiting_to_be_picked_up
    )


def _due(session: Session, now: datetime, n_days: int) -> list[User]:
    """The people under ``due_clause``, the longest unused first (a key
    with no date at all before any dated one)."""
    people = session.exec(select(User).where(due_clause(now, n_days))).all()
    return sorted(people, key=lambda u: (idle_since(u) or datetime.min, u.username))


def used_in_the_record(session: Session, user_ids: list[int], now: datetime, n_days: int) -> set[int]:
    """The accounts among ``user_ids`` with requests of their own key in
    the usage record since the cutoff's local day. Requests an application
    sent for a person (``via_user_id``) are that person's usage and not
    their key's use, so they do not count."""
    if not user_ids:
        return set()
    first = cutoff(now, n_days).replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date()
    groups = aggregate(
        session, first, local_today() + timedelta(days=1), ("user_id", "via_user_id"), user_ids=user_ids,
    )
    return {int(uid) for (uid, via), entry in groups.items() if not int(via or 0) and entry["requests"]}


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------

def _names(usernames: list[str], limit: int = 10) -> str:
    shown = ", ".join(usernames[:limit])
    return shown + (f" and {len(usernames) - limit} more" if len(usernames) > limit else "")


def reconcile(
    session: Session, *, mode: str, n_days: int = DEFAULT_DAYS, max_per_run: int = DEFAULT_MAX_PER_RUN,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Find the unused keys and, in ``enforce``, replace up to
    ``max_per_run`` of them, the longest unused first. Commits.

    Returns ``{"due", "replaced", "waiting", "in_use"}``: how many keys are
    due, the usernames whose key was replaced in this run, how many are left
    for a later run, and the usernames the stamp calls unused while the
    usage record shows requests (never replaced).
    """
    now = now or _utcnow()
    candidates = _due(session, now, n_days)
    used = used_in_the_record(session, [int(u.id) for u in candidates], now, n_days)
    in_use = [u.username for u in candidates if u.id in used]
    due = [u for u in candidates if u.id not in used]
    to_replace = due[:max_per_run] if mode == "enforce" else []

    acted: list[tuple[int, str, datetime | None, bool]] = []
    for person in to_replace:
        since, never = idle_since(person), person.api_key_last_used_at is None
        issue_api_key(person)
        person.api_key_replaced_at = now
        session.add(person)
        acted.append((int(person.id), person.username, since, never))
    session.commit()

    # After the commit: the trail says what happened, never what was about
    # to. It names the account and why; a key is never part of it.
    for user_id, username, since, never in acted:
        audit.record_job(
            JOB_NAME, user_id=user_id, username=username, action="replaced",
            reason=f"API key unused for {n_days} days or more",
            unused_since=(since.isoformat() + "Z") if since else "unknown",
            never_used=never,
        )
    return {
        "due": len(due), "replaced": [name for _, name, _, _ in acted],
        "waiting": len(due) - len(acted) if mode == "enforce" else 0, "in_use": in_use,
    }


def summary(mode: str, n_days: int, result: dict[str, Any]) -> str:
    """One line for the log and ``scheduled_jobs.last_detail``."""
    look: list[str] = []
    parts: list[str] = []
    if result["in_use"]:
        look.append(
            f"{ATTENTION}{len(result['in_use'])} keys have no use on record for {n_days} days but their accounts "
            f"have requests in the usage record ({_names(result['in_use'], 5)}): not replaced. The key's "
            "last-use stamp may not be written"
        )
    if result["replaced"]:
        parts.append(f"replaced: {_names(result['replaced'])}")
    if result["waiting"]:
        parts.append(f"{result['waiting']} more at the next run")
    if mode == "monitor" and result["due"]:
        parts.append(f"{result['due']} keys unused for {n_days} days or more")
    if not look and not parts:
        parts.append("nothing unused")
    return _PART_SEP.join([*look, mode, *parts])


def run(session: Session) -> str:
    s = settings()
    if s["mode"] == "off":
        return "off"
    result = reconcile(session, mode=s["mode"], n_days=s["days"], max_per_run=s["max_per_run"])
    line = summary(s["mode"], s["days"], result)
    if result["replaced"] or ATTENTION in line:
        logger.warning("Unused keys | {}", line)
    return line


def _interval() -> float:
    if settings()["mode"] == "off":
        return 0.0
    return env_seconds("UNUSED_KEY_INTERVAL_S", DEFAULT_INTERVAL_S)


JOB = Job(name=JOB_NAME, interval=_interval, run=run)


# ---------------------------------------------------------------------------
# For the pages
# ---------------------------------------------------------------------------

def replaced_for(user: User) -> datetime | None:
    """When the job replaced this account's key, while the new key has not
    been used: what the dashboard tells the person. None once they use it
    (or regenerate it themselves: ``issue_api_key`` clears the mark)."""
    if user.api_key_replaced_at is not None and user.api_key_last_used_at is None:
        return user.api_key_replaced_at
    return None


# ---------------------------------------------------------------------------
# The mail about a replacement (sent by client_mail.send_due)
# ---------------------------------------------------------------------------

def mail_due(session: Session, now: datetime | None = None, retry_s: float = 0.0) -> list[User]:
    """The people waiting for the mail about their replaced key, the
    earliest replacement first: the key is the job's and still unused
    (``replaced_for``), it was replaced within ``MAIL_WINDOW_DAYS``, no mail
    about it went out, and a failed attempt is at least ``retry_s`` old.
    Never a disabled account, and nobody while ``UNUSED_KEY_MAIL`` is off."""
    if not settings()["mail"]:
        return []
    now = now or _utcnow()
    attempted = User.api_key_replaced_mail_attempted_at
    stmt = (
        select(User)
        .where(User.api_key_replaced_at.is_not(None))  # type: ignore[union-attr]
        .where(User.api_key_replaced_at >= now - timedelta(days=MAIL_WINDOW_DAYS))  # type: ignore[operator]
        .where(User.api_key_last_used_at.is_(None))  # type: ignore[union-attr]
        .where(User.api_key_replaced_mailed_at.is_(None))  # type: ignore[union-attr]
        .where(attempted.is_(None) | (attempted <= now - timedelta(seconds=retry_s)))  # type: ignore[union-attr,operator]
        .where(User.is_disabled == False)  # noqa: E712
        .where(~service_account_clause())
        .order_by(User.api_key_replaced_at, User.username)
    )
    return list(session.exec(stmt).all())


def claim_mail(session: Session, user_id: int, attempted_before: datetime | None, stamp: datetime) -> bool:
    """Claim one person's mail before it is sent: a compare-and-set on the
    attempt as it was when the mail was prepared, so the job and an admin's
    click (or two workers) never both mail them. Commits."""
    attempted = User.api_key_replaced_mail_attempted_at
    unchanged = attempted.is_(None) if attempted_before is None else attempted == attempted_before  # type: ignore[union-attr]
    claimed = session.execute(
        update(User)
        .where(User.id == user_id, unchanged, User.api_key_replaced_mailed_at.is_(None))  # type: ignore[union-attr]
        .values(api_key_replaced_mail_attempted_at=stamp)
    ).rowcount == 1
    session.commit()
    return claimed


def stamp_mail(session: Session, user_id: int, stamp: datetime, ok: bool) -> None:
    """Record how the send went. Only on the key the mail was about: one
    regenerated meanwhile has no replacement to mail about. Commits."""
    values: dict[str, Any] = {"api_key_replaced_mail_attempted_at": stamp}
    if ok:
        values["api_key_replaced_mailed_at"] = stamp
    session.execute(
        update(User).where(User.id == user_id, User.api_key_replaced_at.is_not(None)).values(**values)  # type: ignore[union-attr]
    )
    session.commit()


def _entry(user: User) -> dict[str, Any]:
    return {
        "id": user.id, "username": user.username, "display_name": user.display_name or "",
        "org_code": user.org_code or "", "since": idle_since(user),
        "never_used": user.api_key_last_used_at is None,
    }


def status_off() -> dict[str, Any]:
    """``status`` of a job that is off, or that cannot be read."""
    return {
        "mode": "off", "days": DEFAULT_DAYS, "max_per_run": 0,
        "people": [], "people_count": 0, "service_accounts": [], "service_count": 0,
        "problem": "", "notes": [], "checked_at": None, "mail": False,
    }


def status(session: Session) -> dict[str, Any]:
    """What the admin page shows, read from ``users`` and ``scheduled_jobs``
    as they are (nothing is stored for it): the mode, the people whose key
    is due, the service accounts whose key is as old (listed only, never
    replaced), and what the last run asked an admin to read. The lists are
    the first ``LIST_LIMIT``; the counts are of all."""
    s = settings()
    out = {**status_off(), "mode": s["mode"], "days": s["days"], "max_per_run": s["max_per_run"], "mail": s["mail"]}
    if s["mode"] == "off":
        return out
    now = _utcnow()
    people = _due(session, now, s["days"])
    services = session.exec(
        select(User)
        .where(idle_clause(now, s["days"]) & service_account_clause() & (User.is_disabled == False))  # noqa: E712
        .order_by(User.username)
    ).all()
    out["people_count"], out["service_count"] = len(people), len(services)
    out["people"] = [_entry(u) for u in people[:LIST_LIMIT]]
    out["service_accounts"] = [_entry(u) for u in services[:LIST_LIMIT]]
    job = session.get(ScheduledJob, JOB_NAME)
    if job is not None:
        out["checked_at"] = job.last_finished_at
        if job.last_status == "error":
            out["problem"] = job.last_detail or "the last run failed"
        elif job.last_status == "ok":
            out["notes"] = [
                part[len(ATTENTION):] for part in (job.last_detail or "").split(_PART_SEP)
                if part.startswith(ATTENTION)
            ]
    return out
