"""The AD detector's role check: a person who lost the gateway's role is
suspended until they have it back.

A person's API key keeps working when their role of the gateway's client is
taken away at Keycloak: a key is not a token, and nothing on the request path
asks Keycloak. This job closes that gap. Off unless
``AD_DETECTOR_ROLE_CHECK_ENABLED`` is on, the module itself is served
(``ad_detector.unavailable_reason``), people sign in with Keycloak and the
detector's API can be asked (``AD_DETECTOR_KEYCLOAK_*``, ``AD_DETECTOR_API_URL``).

Every ``AD_DETECTOR_ROLE_CHECK_INTERVAL_S`` (an hour) one worker reads
everybody from the detector's API (``GET users``, which lists each person's
roles) and keeps, per person, whether their roles of the gateway's client
(``KEYCLOAK_CLIENT_ID``) let them in, as ``keycloak.access_of`` reads them:
the sign-in's own answer, for someone who is not signing in.

- **Changed, and without a role.** Only a person this check has seen *with*
  a role and now sees without one is acted on (``ad_detector_access.lost_at``).
  The first time a person is seen is a baseline and changes nothing, so
  switching the check on suspends nobody, and an account an admin made for a
  person who never had a role is left alone.
- **Suspended.** With ``AD_DETECTOR_MODE=enforce`` that person's account is
  disabled, with an audit row as ``job:ad-detector``; in ``monitor`` the
  admin's Status tab lists them and nothing is changed.
- **An account for who has none.** A person the read lists as enabled, with
  a role that lets them in, and without an account gets one, as their first
  sign-in would make it (``ad_detector.provision``), in either mode.
- **For the time being.** When a later read sees the role again, the account
  this check disabled is enabled again, with an audit row. Only what this
  check disabled (``suspended_at``): never an account an admin disabled
  before, and never one the directory reports disabled or deleted (the
  leaver's mark).

A read that cannot be relied on concludes nothing: a page that failed, a
person without a ``roles`` list, and a read in which nobody at all holds a
role (the module's client cannot see the gateway's roles at the detector:
that is not everybody losing theirs). No cap otherwise: what the detector
reports is taken as it is.

Never a service account, never a deletion. The detector is asked before the
database is used: no pooled connection is held while it answers.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, NamedTuple

from sqlmodel import Session, select

from app.core import auth, keycloak
from app.core.logger import logger
from app.models.schema import AdDetectorAccess, ScheduledJob, User, service_account_clause
from app.services import ad_detector, audit
from app.services.scheduler import Job, env_seconds

JOB_NAME = "ad_detector_roles"
DEFAULT_INTERVAL_S = 3600.0
_SWITCH = "AD_DETECTOR_ROLE_CHECK_ENABLED"
_TRUE = {"1", "true", "yes", "on"}
_PAGE = 500               # the API's largest page
# 400 pages of 500: a directory with more people than that is not one this
# read was written for, and an endless loop must not be possible.
_MAX_PAGES = 400
_PAUSE_S = 0.1            # the API takes 20 requests a second from one address
_LIST_KEYS = ("users", "items", "data", "results")
_NAMES_SHOWN = 20


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Settings (.env only)
# ---------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    """Read from the environment on each call. The connection is the
    module's own (``ad_detector.settings``); the client whose roles count is
    the one people sign in with (``KEYCLOAK_CLIENT_ID``), because what a role
    gives is the sign-in's to say."""
    return {
        **ad_detector.settings(),
        "role_check": os.getenv(_SWITCH, "").strip().lower() in _TRUE,
        "gateway_client": keycloak.settings()["client_id"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why nobody's roles are read, or None when the check works."""
    s = s or settings()
    if not s["role_check"]:
        return f"{_SWITCH} is not on"
    reason = ad_detector.unavailable_reason(s)
    if reason is not None:
        return f"the AD detector module is not served ({reason})"
    if auth.sso_provider() != "keycloak":
        return "sign-in is not Keycloak (SSO_PROVIDER): a Keycloak role gives nothing here"
    missing = ad_detector.missing_for_api(s)
    if missing:
        return "not set: " + ", ".join(missing)
    return None


def is_enabled() -> bool:
    try:
        return unavailable_reason() is None
    except Exception:
        return False


def _interval() -> float:
    return env_seconds("AD_DETECTOR_ROLE_CHECK_INTERVAL_S", DEFAULT_INTERVAL_S) if is_enabled() else 0.0


def log_status() -> None:
    """One line at startup. Called from the lifespan, so it never raises."""
    try:
        s = settings()
        reason = unavailable_reason(s)
        if reason is None:
            logger.info(
                "AD detector | role check: a person who lost every role of '{}' that lets them in is {} | every {:.0f}s",
                s["gateway_client"],
                "suspended until they have one again" if s["mode"] == "enforce" else "listed for the admin (monitor)",
                _interval(),
            )
        elif s["role_check"]:
            logger.error("AD detector | role check: {} is on but nobody's roles are read: {}", _SWITCH, reason)
    except Exception as exc:
        logger.error("AD detector | role check: the settings could not be read ({})", type(exc).__name__)


# ---------------------------------------------------------------------------
# Reading the detector (no database)
# ---------------------------------------------------------------------------

class Reading(NamedTuple):
    access: dict[str, tuple[str, bool]]   # guid -> (username, has a role that lets them in)
    unreadable: int                        # people whose roles the answer did not say
    eligible: list[ad_detector.Candidate]  # enabled, with a role: who gets an account if they have none


def people_of(body: Any) -> list | None:
    """The list of people in one page of the API's answer, or None when
    there is none to be found."""
    if isinstance(body, list):
        return body
    if not isinstance(body, dict):
        return None
    for key in _LIST_KEYS:
        if isinstance(body.get(key), list):
            return body[key]
    lists = [value for value in body.values() if isinstance(value, list)]
    return lists[0] if len(lists) == 1 else None


def access_in(entry: Any, client: str) -> tuple[str, str, bool] | None:
    """``(guid, username, has a role that lets them in)`` for one person of
    the API's answer, or None when the answer does not say: no ``roles``
    list is never read as "no role", and a person outside the client's scope
    at the detector is not one whose roles it shows whole."""
    if not isinstance(entry, dict) or entry.get("in_scope") is False:
        return None
    guid, username, roles = entry.get("guid"), entry.get("username"), entry.get("roles")
    if not isinstance(guid, str) or not guid.strip() or not isinstance(username, str) or not username.strip():
        return None
    access = ad_detector.access_by_roles(roles, client)
    if access is None:
        return None
    return guid.strip().lower(), username.strip(), access[0]


def read(s: dict[str, Any] | None = None) -> Reading:
    """Everybody the detector lists, with whether their roles let them in.
    Blocking. Raises ``DirectoryError`` whenever the whole of it could not be
    read: half a list is not an answer."""
    s = s or settings()
    token = ad_detector.api_sign_in(s)
    access: dict[str, tuple[str, bool]] = {}
    eligible: list[ad_detector.Candidate] = []
    unreadable = 0
    cursor: str | None = None
    for page in range(_MAX_PAGES):
        params: dict[str, Any] = {"limit": _PAGE, **({"cursor": cursor} if cursor else {})}
        status_code, body = ad_detector.api_call("GET", "users", token, s, **params)
        if status_code != 200:
            raise ad_detector.DirectoryError(f"the detector refused the list of people: HTTP {status_code}")
        people = people_of(body)
        if people is None:
            raise ad_detector.DirectoryError("the detector's answer holds no list of people")
        for entry in people:
            found = access_in(entry, s["gateway_client"])
            if found is None:
                unreadable += 1
                continue
            guid, username, has = found
            access[guid] = (username, has)
            person = ad_detector.candidate(entry, s["gateway_client"])
            if person is not None:
                eligible.append(person)
        cursor = body.get("next_cursor") if isinstance(body, dict) else None
        if not isinstance(cursor, str) or not cursor:
            return Reading(access, unreadable, eligible)
        time.sleep(_PAUSE_S)
    raise ad_detector.DirectoryError(f"the list of people did not end after {_MAX_PAGES} pages")


# ---------------------------------------------------------------------------
# The accounts follow it
# ---------------------------------------------------------------------------

class _Outcome(NamedTuple):
    lost: list[str]                                # usernames seen with a role before and without one now
    suspended: list[tuple[int, str, datetime]]     # (account id, username, since when without a role)
    restored: list[tuple[int, str]]                # (account id, username)


def _without(rows: list[AdDetectorAccess]) -> dict[str, datetime]:
    """Lower-cased username → since when, for the people seen with a role
    before and without one now. A name can belong to a person who left and
    to a new one: whoever of them has a role has the name."""
    having = {row.username.strip().lower() for row in rows if row.has_access}
    out: dict[str, datetime] = {}
    for row in rows:
        name = row.username.strip().lower()
        if row.lost_at is not None and not row.has_access and name not in having:
            out[name] = min(out.get(name, row.lost_at), row.lost_at)
    return out


def apply(session: Session, reading: Reading, s: dict[str, Any], *, now: datetime | None = None) -> _Outcome:
    """Keep what was read and make the accounts follow it. Commits."""
    now = now or _utcnow()
    kept = {row.guid: row for row in session.exec(select(AdDetectorAccess)).all()}
    for guid, (username, has) in reading.access.items():
        row = kept.get(guid)
        if row is None:
            # A baseline: nothing is concluded from the first time a person is seen.
            row = kept[guid] = AdDetectorAccess(guid=guid, username=username, has_access=has, seen_at=now)
        else:
            if row.has_access and not has:
                row.lost_at = now
            elif has:
                row.lost_at = None
            row.username, row.has_access, row.seen_at = username, has, now
        session.add(row)
    session.flush()

    rows = list(kept.values())
    without = _without(rows)
    having = {row.username.strip().lower() for row in rows if row.has_access}
    held = {row.username.strip().lower() for row in rows if row.suspended_at is not None}
    left = ad_detector.reported(session) if (held & having) else set()
    people = {
        person.username.strip().lower(): person
        for person in session.exec(select(User).where(~service_account_clause())).all()
    }
    suspended: list[tuple[int, str, datetime]] = []
    restored: list[tuple[int, str]] = []

    if s["mode"] == "enforce":
        for name, since in sorted(without.items()):
            person = people.get(name)
            if person is None or person.is_disabled:
                continue  # disabled already, by an admin or as a leaver: not this check's to undo later
            person.is_disabled = True
            session.add(person)
            for row in rows:
                if row.username.strip().lower() == name and row.lost_at is not None:
                    row.suspended_at = now
                    session.add(row)
            suspended.append((int(person.id), person.username, since))

    # The role is back: undo what this check did, whatever the mode is now.
    for name in sorted(held & having):
        person = people.get(name)
        if person is not None and person.is_disabled and person.sso_disabled_at is None and name not in left:
            person.is_disabled = False
            session.add(person)
            restored.append((int(person.id), person.username))
        for row in rows:
            if row.username.strip().lower() == name:
                row.suspended_at = None
                session.add(row)
    session.commit()
    return _Outcome(sorted(without), suspended, restored)


def run(session: Session) -> str:
    """The job's body. Raises when the read cannot be relied on, so that the
    job's record says so and nothing is concluded."""
    s = settings()
    reason = unavailable_reason(s)
    if reason is not None:
        return f"off: {reason}"
    reading = read(s)  # before the session is first used
    if not reading.access:
        raise ad_detector.DirectoryError("the detector listed nobody whose roles it says: nothing was concluded")
    with_role = sum(1 for _, has in reading.access.values() if has)
    if not with_role:
        raise ad_detector.DirectoryError(
            f"nobody the detector lists holds a role of '{s['gateway_client']}' that lets a person in: nothing was "
            "concluded (can the module's client read that client's roles there?)"
        )
    outcome = apply(session, reading, s)
    made = ad_detector.provision(reading.eligible, s)

    # After the commit: the trail says what happened, never what was about to.
    for user_id, username, since in outcome.suspended:
        audit.record_job(
            ad_detector.JOB_NAME, user_id=user_id, username=username, is_disabled=True,
            reason="no role of the gateway's client any more", without_since=since.isoformat() + "Z",
        )
    for user_id, username in outcome.restored:
        audit.record_job(
            ad_detector.JOB_NAME, user_id=user_id, username=username, is_disabled=False,
            reason="has a role of the gateway's client again",
        )
    if outcome.suspended or outcome.restored:
        logger.warning(
            "AD detector | role check | suspended: {} | enabled again: {}",
            ", ".join(name for _, name, _ in outcome.suspended) or "-",
            ", ".join(name for _, name in outcome.restored) or "-",
        )
    return (
        f"{len(reading.access)} people read, {with_role} with a role"
        + (f", {reading.unreadable} whose roles were not said" if reading.unreadable else "")
        + f"; {len(outcome.lost)} lost theirs, {len(outcome.suspended)} suspended now, "
        f"{len(outcome.restored)} enabled again; {len(made)} account(s) made"
    )


JOB = Job(name=JOB_NAME, interval=_interval, run=run)


# ---------------------------------------------------------------------------
# For the admin page
# ---------------------------------------------------------------------------

def status(session: Session) -> dict[str, Any]:
    """What the admin's Status tab says of the check: the settings and the
    database's records as they are. Asks the detector nothing."""
    s = settings()
    reason = unavailable_reason(s)
    out: dict[str, Any] = {
        "asked": s["role_check"], "reason": reason or "", "mode": s["mode"], "client": s["gateway_client"],
        "read_at": None, "known": 0, "waiting": [], "suspended": [],
    }
    if reason is not None:
        return out
    record = session.get(ScheduledJob, JOB_NAME)
    if record is not None and record.last_status == "ok":
        out["read_at"] = record.last_finished_at
    rows = session.exec(select(AdDetectorAccess)).all()
    out["known"] = len(rows)
    without = _without(list(rows))
    if not without:
        return out
    held = {row.username.strip().lower() for row in rows if row.suspended_at is not None}
    for person in session.exec(select(User).where(~service_account_clause()).order_by(User.username)).all():
        name = person.username.strip().lower()
        if name not in without:
            continue
        if not person.is_disabled:
            out["waiting"].append(person.username)
        elif name in held:
            out["suspended"].append(person.username)
    return out
