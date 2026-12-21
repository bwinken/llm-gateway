"""Changes in the directory (AD), as its change detector reports them.

Keycloak imports people from the directory by a periodic sync that raises no
event, so the hourly leaver check (``offboarding``) learns that a person
left up to an hour later. The directory's change detector (a service of its
own, outside this repository) compares the directory with its own snapshot
and posts each difference, signed, to

    POST /v1/webhooks/ad-detector        (app/routers/webhooks_api.py)

Off unless ``AD_DETECTOR_ENABLED`` is on and the webhook's secret is set
(``unavailable_reason``); the route is a 404 otherwise.

What an event does here. Every event about a person carries the person's
whole state after the change (``user``) and the detector's counter for them
(``rev``). The state is kept per person in ``ad_detector_users`` and taken
only when its ``rev`` is newer, so an event that arrives twice, late or out
of order cannot put an older state back. The accounts then follow what is
kept (``_reconcile``), as they follow Keycloak's answer in ``offboarding``:

- a person the directory reports disabled or deleted gets
  ``users.sso_disabled_at`` (the admin's *Needs attention* lists them); with
  ``AD_DETECTOR_MODE=enforce`` the account is disabled too, with an audit
  row;
- a person who is enabled again loses the mark, and nothing else: an admin
  enables the account;
- a person whose department (``org_code``) differs gets the directory's,
  with an audit row. Never a leaver's (a disabled
  person, or one moved to an org code listed in
  ``AD_DETECTOR_LEAVER_ORG_CODES``);
- a rename changes no account (an account is its username): the admin is
  told which account still carries the old name.

- **A person the directory lists with a role that lets them in** and who
  has no account gets one, as their first sign-in would make it
  (``provision``, through ``auth._sync_user``), with an audit row, in
  ``monitor`` and ``enforce`` alike. Read from what carries a person's whole
  list of roles: a resync's ``sync.users`` and the role check's read. Only
  while people sign in with Keycloak, whose roles these are.

It never deletes an account, never enables one and never touches a service
account (the role check, ``ad_detector_roles``, enables again only what it
suspended itself). Groups, roles and the other attributes are answered and ignored.
There is no cap on how many accounts an event, or an hour of them, may
change: what the detector reports is taken as it is (the owner's decision).

A *resync* (``sync.started`` → ``sync.users`` … → ``sync.completed``) is the
detector sending everybody again, asked for by an admin after events were
missed: the button of the admin's AD detector page, or
``scripts/ad_detector_resync.py``. People the gateway knew who are not in a
resync it saw whole are taken as deleted.

What the admin's AD detector page (``GET /admin/ad-detector``) lists is read
here too: who changed in the directory and what (``changes``: the events
taken, each with the person it named and what differed from the state kept),
and the accounts of the people it reports as having left (``left``).

The handling is blocking (the database): the route runs it in the
threadpool, with its own short-lived session.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, NamedTuple

import httpx
import sqlalchemy as sa
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core import auth, keycloak
from app.core.database import engine
from app.core.logger import logger
from app.models.schema import (
    AdDetectorEvent,
    AdDetectorRefusal,
    AdDetectorSync,
    AdDetectorUser,
    User,
    service_account_clause,
)
from app.services import audit, offboarding

JOB_NAME = "ad-detector"          # the audit actor: job:ad-detector
ROUTE = "/v1/webhooks/ad-detector"
EVENT_VERSION = 1
MIN_SECRET_CHARS = 16
KEEP_EVENTS_DAYS = 90             # event ids are kept this long (``rev`` guards what is older)
_PRUNE_EVERY_S = 3600.0
_TIMEOUT_S = 15.0
_TRUE = {"1", "true", "yes", "on"}

# What a person reported disabled or deleted means for their account:
# ``monitor`` marks it for the admin, ``enforce`` also disables it.
MODES = ("monitor", "enforce")

ENABLED, DISABLED, DELETED = "enabled", "disabled", "deleted"

# The events that carry a person's whole state. ``user.roles_changed`` does
# not (its ``user`` is the id, the name and a ``rev`` only), so it is not here.
USER_STATE_TYPES = frozenset({
    "user.created", "user.disabled", "user.enabled", "user.dept_changed", "user.groups_changed",
    "user.renamed", "user.email_changed", "user.display_name_changed", "user.upn_changed", "user.deleted",
})

# An event's type as the admin's page names it. A type that is not here is
# shown as it was sent.
EVENT_LABELS = {
    "user.created": "New in the directory",
    "user.disabled": "Disabled",
    "user.enabled": "Enabled again",
    "user.dept_changed": "Department changed",
    "user.groups_changed": "Groups changed",
    "user.renamed": "Renamed",
    "user.email_changed": "Mail address changed",
    "user.display_name_changed": "Display name changed",
    "user.upn_changed": "Sign-in name (UPN) changed",
    "user.deleted": "Deleted from the directory",
    "user.roles_changed": "Roles changed",
    "webhook.disabled": "Webhook switched off at the detector",
    "webhook.enabled": "Webhook switched back on",
    "webhook.removed": "Webhook removed at the detector",
    "sync.started": "Resync started",
    "sync.users": "Resync: a batch of people",
    "sync.groups": "Resync: a batch of groups",
    "sync.roles": "Resync: a batch of roles",
    "sync.completed": "Resync completed",
}
# What the page's list of changes can be narrowed to: events about a person
# who has an account here, about any person, or everything taken.
SHOW = ("accounts", "people", "all")
CHANGES_SHOWN = 200
_NOTE_MAX = 240

# A delivery the gateway did not take, by kind (``note_refusal``). The first
# three come from a sender whose signature was not found right, which is
# anybody; the others from the detector itself, or from the gateway failing.
NO_SIGNATURE = "no_signature"            # no header, or one that cannot be a signature
BAD_SIGNATURE = "invalid_signature"      # a signature, of another secret or another body
PROBE = "probe"                          # the preflight's, wrong on purpose (``PROBE_SIGNATURE``)
TOO_LARGE = "too_large"
NOT_AN_EVENT = "validation_error"        # signed, and not an event the gateway can read
UNSUPPORTED_VERSION = "unsupported_version"
FAILED = "failed"                        # the gateway's own failure: answered with a 5xx
# The kinds that say something is wrong between the detector and the gateway.
# A request without a signature is not the detector's (it always signs), and
# the probe is an admin's own.
REFUSALS_TO_LOOK_AT = frozenset({BAD_SIGNATURE, TOO_LARGE, NOT_AN_EVENT, UNSUPPORTED_VERSION, FAILED})
# What ``scripts/ad_detector_preflight.py --url`` sends: a header that could
# be a signature and is nobody's, so its 401 is known for what it is.
PROBE_SIGNATURE = "0" * 64
# A kind's count is written at most this often by a worker, so a sender
# without the secret costs the database one small write a minute.
_NOTE_EVERY_S = 60.0
# Refusals of one kind are one run until this long passes without one; the
# Status tab speaks of a run only while it is that recent.
REFUSAL_RUN_S = 3600.0

_last_prune = 0.0
_prune_lock = threading.Lock()
_noted: dict[str, tuple[float, int]] = {}   # kind -> (when this worker last wrote it, refusals since)
_note_lock = threading.Lock()


class DirectoryError(RuntimeError):
    """The detector's API could not be asked, or its answer cannot be used."""


class _Invalid(ValueError):
    """An event that is signed and is JSON, but is not shaped as an event is."""


# ---------------------------------------------------------------------------
# Settings (.env only)
# ---------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    """Read from the environment on each call. Every setting is the
    module's own (``AD_DETECTOR_*``): nothing is taken from the leaver
    check's (``OFFBOARDING_*``) or from the sign-in's realm, because nobody
    wrote that it should be. A mode that is not one of ``MODES`` is
    ``monitor``: a typo never makes the gateway disable accounts."""
    raw_mode = os.getenv("AD_DETECTOR_MODE", "").strip().lower()
    return {
        "enabled": os.getenv("AD_DETECTOR_ENABLED", "").strip().lower() in _TRUE,
        "secret": os.getenv("AD_DETECTOR_WEBHOOK_SECRET", "").strip(),
        # A second secret, accepted beside the first while the detector's
        # side is being changed to it.
        "secret_next": os.getenv("AD_DETECTOR_WEBHOOK_SECRET_NEXT", "").strip(),
        # The detector's API, up to and with its version: https://<host>/directory/v1
        "api_url": os.getenv("AD_DETECTOR_API_URL", "").strip().rstrip("/"),
        # This gateway's webhook as the detector's configuration names it.
        "webhook_name": os.getenv("AD_DETECTOR_WEBHOOK_NAME", "").strip(),
        # The client the detector's API knows this gateway as. The realm URL:
        # https://<keycloak>/realms/<realm>.
        "keycloak_url": os.getenv("AD_DETECTOR_KEYCLOAK_URL", "").strip().rstrip("/"),
        "client_id": os.getenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "").strip(),
        "client_secret": os.getenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "").strip(),
        # One CA bundle (PEM) for both calls this module makes: Keycloak and the API.
        "ca_file": os.getenv("AD_DETECTOR_CA_FILE", "").strip(),
        "leaver_org_codes": {
            code.strip().lower() for code in os.getenv("AD_DETECTOR_LEAVER_ORG_CODES", "").split(",") if code.strip()
        },
        "mode": raw_mode if raw_mode in MODES else "monitor",
        # Written, and not a mode: said at startup, on the Status tab and by the preflight.
        "mode_invalid": bool(raw_mode) and raw_mode not in MODES,
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why the webhook is not served, or None when it is. Anything that is
    not clearly "on and able to tell a real event from a forged one" is off."""
    s = s or settings()
    if not s["enabled"]:
        return "AD_DETECTOR_ENABLED is not on"
    if not s["secret"]:
        return "AD_DETECTOR_WEBHOOK_SECRET is not set"
    for name, value in (("AD_DETECTOR_WEBHOOK_SECRET", s["secret"]), ("AD_DETECTOR_WEBHOOK_SECRET_NEXT", s["secret_next"])):
        if value and len(value) < MIN_SECRET_CHARS:
            return f"{name} is shorter than {MIN_SECRET_CHARS} characters"
    return None


def is_enabled() -> bool:
    return unavailable_reason() is None


def log_status() -> None:
    """One line at startup. Called from the lifespan, so it never raises: a
    module that is off by default must not be able to stop the gateway."""
    try:
        s = settings()
        reason = unavailable_reason(s)
        if reason is None:
            logger.info(
                "AD detector: on | {} is served | accounts: {} | second secret: {}",
                ROUTE, "disabled by the gateway" if s["mode"] == "enforce" else "marked for the admin",
                "accepted" if s["secret_next"] else "none",
            )
        elif s["enabled"]:
            logger.error("AD detector: AD_DETECTOR_ENABLED is on but {} is not served: {}", ROUTE, reason)
        if s["mode_invalid"]:
            logger.error("AD detector: AD_DETECTOR_MODE is neither monitor nor enforce; it is taken as monitor "
                         "(accounts are marked, never disabled)")
    except Exception as exc:
        logger.error("AD detector: its settings could not be read ({}); it is not served", type(exc).__name__)


# ---------------------------------------------------------------------------
# The signature
# ---------------------------------------------------------------------------

def sign(secret: str, raw: bytes) -> str:
    """The detector's signature of a body: HMAC-SHA256 over the bytes as
    they were sent, lower-case hex."""
    return hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def well_formed(signature: str) -> bool:
    """Whether a header could be a signature at all (64 lower-case hex
    digits). What is not is refused before the body is read: a sender
    without the secret must not make the gateway hold a large body."""
    given = (signature or "").strip()
    return len(given) == 64 and all(c in "0123456789abcdef" for c in given)


def verify(raw: bytes, signature: str, s: dict[str, Any] | None = None) -> bool:
    """Whether ``signature`` is the one a holder of the secret makes for
    exactly these bytes. Compared in constant time, as bytes: a header may
    hold anything."""
    s = s or settings()
    given = (signature or "").strip().encode("utf-8", "replace")
    ok = False
    for secret in (s["secret"], s["secret_next"]):
        if secret and len(secret) >= MIN_SECRET_CHARS:
            ok = hmac.compare_digest(sign(secret, raw).encode("ascii"), given) or ok
    return ok


# ---------------------------------------------------------------------------
# What was refused (for the admin's Status tab)
# ---------------------------------------------------------------------------

def refusal_due(kind: str) -> int:
    """Count one refusal of ``kind`` in this worker's memory, and say how
    many are due to be written now: 0 while the kind was written less than
    ``_NOTE_EVERY_S`` ago. Touches no database, so the route may call it on
    the event loop."""
    with _note_lock:
        last, pending = _noted.get(kind, (None, 0))
        pending += 1
        at = time.monotonic()
        if last is not None and at - last < _NOTE_EVERY_S:
            _noted[kind] = (last, pending)
            return 0
        _noted[kind] = (at, 0)
        return pending


def write_refusals(kind: str, count: int, *, now: datetime | None = None) -> None:
    """Add ``count`` refusals to the kind's one row. Blocking, with a session
    of its own, and it never raises: the answer to the sender is the same
    whether or not the count was kept. Only the kind is kept, and when."""
    try:
        now = now or _utcnow()
        with Session(engine) as session:
            row = session.get(AdDetectorRefusal, kind)
            if row is None:
                row = AdDetectorRefusal(kind=kind, count=0, since=now, last_at=now)
            elif (now - row.last_at).total_seconds() > REFUSAL_RUN_S:
                row.count, row.since = 0, now   # the run before ended: this is a new one
            row.count += count
            row.last_at = now
            session.add(row)
            session.commit()
    except Exception as exc:
        logger.warning("AD detector | a refusal was not counted ({})", type(exc).__name__)


def note_refusal(kind: str) -> None:
    """Count a delivery that was not taken. Blocking when the count is due
    to be written, so it is for the threadpool; the route's own refusals,
    made on the event loop, go through ``refusal_due`` first."""
    due = refusal_due(kind)
    if due:
        write_refusals(kind, due)


def refusals(session: Session, *, taken_at: datetime | None, now: datetime | None = None) -> list[dict[str, Any]]:
    """The runs of refusals that say something about now, newest first:
    ``{kind, count, since, last_at}``. A run counts while its newest refusal
    is at most ``REFUSAL_RUN_S`` old and newer than the last event taken
    (``taken_at``): a delivery taken since shows that whatever it was is over."""
    now = now or _utcnow()
    out = []
    for row in session.exec(select(AdDetectorRefusal)).all():
        if (now - row.last_at).total_seconds() > REFUSAL_RUN_S:
            continue
        if taken_at is not None and row.last_at <= taken_at:
            continue
        out.append({"kind": row.kind, "count": row.count, "since": row.since, "last_at": row.last_at})
    return sorted(out, key=lambda entry: entry["last_at"], reverse=True)


def reset() -> None:
    """Forget what this worker counted and not yet wrote (the tests)."""
    with _note_lock:
        _noted.clear()


# ---------------------------------------------------------------------------
# One event
# ---------------------------------------------------------------------------

class Candidate(NamedTuple):
    """A person the directory lists as enabled, with a role of the gateway's
    client that lets them in: one who gets an account if they have none."""
    username: str
    display_name: str
    org_code: str
    affiliation: str


@dataclass
class _Outcome:
    disabled: list[tuple[int, str, datetime]] = field(default_factory=list)   # (user id, username, marked since)
    moved: list[tuple[int, str, str, str]] = field(default_factory=list)     # (user id, username, from, to)
    eligible: list[Candidate] = field(default_factory=list)                  # people who may get an account
    detail: str = ""       # a short note for the admin's page, never the body
    subject: str = ""      # the person an event about one person named


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _error(status: int, code: str, message: str) -> tuple[int, dict[str, Any]]:
    return status, {"detail": {"code": code, "message": message}}


_OK: tuple[int, dict[str, Any]] = (200, {"status": "ok"})


def _text(value: Any, limit: int = 256) -> str:
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else ""


def _dict(value: Any, what: str) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(what)
    return value


def handle(raw: bytes, signature: str, *, now: datetime | None = None) -> tuple[int, dict[str, Any]]:
    """Take one delivery: ``(status, body)`` for the route to answer.
    Blocking. The order is the point: nothing of the body is read, kept or
    logged before its signature was found right."""
    s = settings()
    if not verify(raw, signature, s):
        logger.warning("AD detector | refused: the signature does not match")
        note_refusal(PROBE if (signature or "").strip() == PROBE_SIGNATURE else BAD_SIGNATURE)
        return _error(401, "invalid_signature", "The signature does not match the body.")
    try:
        event = json.loads(raw)
    except (ValueError, RecursionError):
        note_refusal(NOT_AN_EVENT)
        return _error(422, "validation_error", "The body is not JSON.")
    event_id = _text(event.get("id"), 128) if isinstance(event, dict) else ""
    kind = _text(event.get("type"), 64) if isinstance(event, dict) else ""
    if not event_id or not kind:
        note_refusal(NOT_AN_EVENT)
        return _error(422, "validation_error", "The body is not an event: it has no id or no type.")
    if type(event.get("version")) is not int or event["version"] != EVENT_VERSION:
        # Not skipped in silence: the detector keeps sending it and tells its
        # admin, and this line tells ours.
        logger.error("AD detector | refused: event format version {!r} is not one this gateway reads (type={})",
                     event.get("version"), kind)
        note_refusal(UNSUPPORTED_VERSION)
        return _error(422, "unsupported_version", "This event format version is not one this gateway reads.")

    now = now or _utcnow()
    try:
        with Session(engine) as session:
            if session.get(AdDetectorEvent, event_id) is not None:
                return _OK  # delivered before: the detector sends at least once
            outcome = _apply(session, event, kind, s, now)
            session.add(AdDetectorEvent(
                id=event_id, type=kind, received_at=now, detail=outcome.detail[:_NOTE_MAX], username=outcome.subject,
            ))
            _prune(session, now)
            session.commit()
    except _Invalid as exc:
        logger.warning("AD detector | refused: not a valid {} event ({})", kind, exc)
        note_refusal(NOT_AN_EVENT)
        return _error(422, "validation_error", f"The event is not valid: {exc}.")
    except IntegrityError:
        return _OK  # the same event, taken by another request a moment ago

    # After the commit: the trail says what happened, never what was about to.
    for user_id, username, since in outcome.disabled:
        audit.record_job(
            JOB_NAME, user_id=user_id, username=username, is_disabled=True,
            reason="disabled or deleted in the directory", reported_since=since.isoformat() + "Z",
        )
    for user_id, username, old, new in outcome.moved:
        audit.record_job(
            JOB_NAME, user_id=user_id, username=username,
            org_code={"from": old, "to": new}, reason="department in the directory",
        )
    provision(outcome.eligible, s)
    if outcome.disabled or outcome.moved:
        logger.warning(
            "AD detector | {} | disabled here: {} | department changed: {}", kind,
            ", ".join(name for _, name, _ in outcome.disabled) or "-",
            ", ".join(f"{name} {old or '(none)'} → {new}" for _, name, old, new in outcome.moved) or "-",
        )
    else:
        logger.info("AD detector | {} taken", kind)
    return _OK


def _apply(session: Session, event: dict, kind: str, s: dict[str, Any], now: datetime) -> _Outcome:
    out = _Outcome()
    if kind in USER_STATE_TYPES:
        user = _dict(event.get("user"), "user")
        out.detail = _take_user(session, user, now, deleted=kind == "user.deleted")
        out.subject = _text(user.get("username"))
        _reconcile(session, s, now, out)
    elif kind == "sync.started":
        out.detail = _sync_started(session, event, now)
    elif kind == "sync.users":
        sync_id = _sync_id(event)
        users = event.get("users")
        if not isinstance(users, list):
            raise _Invalid("users")
        client = gateway_client()
        for user in users:
            _take_user(session, _dict(user, "users[]"), now, sync_id=sync_id)
            found = candidate(user, client)
            if found is not None:
                out.eligible.append(found)
        out.detail = f"{len(users)} people"
    elif kind == "sync.completed":
        out.detail = _sync_completed(session, event, now)
        _reconcile(session, s, now, out)
    elif kind == "webhook.enabled":
        change = event.get("change")
        out.detail = _text(change.get("disabled_at"), 40) if isinstance(change, dict) else ""
    elif kind.startswith("user.") and isinstance(event.get("user"), dict):
        # About one person, without their whole state (``user.roles_changed``,
        # a type this gateway does not know yet): named on the page, not applied.
        out.subject = _text(event["user"].get("username"))
    # Every other type (groups, roles, a webhook switched off or removed, one
    # this gateway does not know yet) is answered and kept by its id alone.
    return out


_STATE_NOTES = {ENABLED: "enabled again", DISABLED: "disabled", DELETED: "deleted"}


def _take_user(session: Session, user: dict, now: datetime, *, deleted: bool = False, sync_id: str = "") -> str:
    """Keep a person's state when it is newer than the one kept. Returns a
    short note of what differed from the state kept, for the admin's page:
    read from the two states, never from the event's ``change``."""
    guid, username, rev = _text(user.get("guid"), 64), _text(user.get("username")), user.get("rev")
    if not guid or not username or type(rev) is not int:
        raise _Invalid("user.guid, user.username or user.rev")
    enabled = user.get("enabled")
    if not deleted and not isinstance(enabled, bool):
        # Without the field nobody could be told apart, and "enabled" would
        # be read from its absence.
        raise _Invalid("user.enabled")
    state = DELETED if deleted else ENABLED if enabled else DISABLED
    org = user.get("org_code")
    org = org.strip() if isinstance(org, str) else ""

    row = session.get(AdDetectorUser, guid)
    if row is None:
        session.add(AdDetectorUser(
            guid=guid, username=username, state=state, org_code=org, rev=rev, sync_id=sync_id, seen_at=now,
        ))
        return f"first seen: {state}" + (f", department {org}" if org and state == ENABLED else "")
    row.seen_at = now
    if sync_id:
        row.sync_id = sync_id
    note = ""
    # The same ``rev`` says the same state, except where one side is a
    # deletion: a person deleted and one listed again are both news.
    newer = rev > row.rev or (rev == row.rev and state != row.state and DELETED in (state, row.state))
    if newer:
        if state == ENABLED and row.state != ENABLED:
            # The one place a mark is taken off: the directory says so of
            # this person now. What is kept about anyone else unmarks nobody.
            account = _person(session, username)
            if account is not None and account.sso_disabled_at is not None:
                account.sso_disabled_at = None
                session.add(account)
        said = [_STATE_NOTES[state]] if state != row.state else []
        if username.lower() != row.username.strip().lower():
            said.append(f"renamed from {row.username}")
            row.renamed_from, row.renamed_at = row.username, now
        if state != DELETED and org != (row.org_code or ""):
            said.append(f"department {row.org_code or '(none)'} → {org or '(none)'}")
        note = "; ".join(said)
        row.username, row.state, row.org_code, row.rev = username, state, org, rev
    elif rev < row.rev:
        note = "older than the state kept: not applied"
    else:
        note = "nothing new: already taken from another event of the same change"
    session.add(row)
    return note


def _person(session: Session, username: str) -> User | None:
    """A person's account by its username, without regard to case (as the
    leaver check matches). Never a service account."""
    return session.exec(
        select(User).where(func.lower(User.username) == username.strip().lower(), ~service_account_clause())
    ).first()


# ---------------------------------------------------------------------------
# The accounts follow what is kept
# ---------------------------------------------------------------------------

def _verdicts(session: Session) -> dict[str, tuple[str, str]]:
    """Lower-cased username → (state, org code) as the directory last said.
    A name can belong to a deleted person and to a new one: the enabled one
    is who has it now."""
    out: dict[str, tuple[str, str]] = {}
    rows = session.exec(select(AdDetectorUser)).all()
    for row in rows:
        if row.state != ENABLED:
            out[row.username.strip().lower()] = (row.state, "")
    for row in rows:
        if row.state == ENABLED:
            out[row.username.strip().lower()] = (ENABLED, row.org_code or "")
    return out


def reported(session: Session) -> set[str]:
    """The lower-cased usernames the directory reports disabled or deleted,
    for the leaver check: its hourly run must not take off a mark that came
    from here (a person deleted from the directory is one Keycloak no longer
    knows, which by itself says nothing). Empty while the module is off."""
    if not is_enabled():
        return set()
    return {name for name, (state, _) in _verdicts(session).items() if state != ENABLED}


def _due(session: Session, s: dict[str, Any]) -> tuple[list[User], list[User], list[tuple[User, str]]]:
    """Read only: the people to mark, the marked-or-to-mark whose account is
    still active, and the people whose department differs."""
    verdicts = _verdicts(session)
    to_mark: list[User] = []
    active: list[User] = []
    moves: list[tuple[User, str]] = []
    if not verdicts:
        return to_mark, active, moves
    people = session.exec(select(User).where(~service_account_clause()).order_by(User.username)).all()
    for person in people:
        verdict = verdicts.get(person.username.strip().lower())
        if verdict is None:
            continue
        state, org = verdict
        if state != ENABLED:
            if person.sso_disabled_at is None:
                to_mark.append(person)
            if not person.is_disabled:
                active.append(person)
        elif org and org.lower() not in s["leaver_org_codes"] and not offboarding._same_department(person.org_code, org):
            moves.append((person, org))
    return to_mark, active, moves


def _reconcile(session: Session, s: dict[str, Any], now: datetime, out: _Outcome) -> None:
    """Mark, disable (``enforce``) and move everyone the kept states say to.
    No cap: what the detector reports is taken as it is. Does not commit."""
    session.flush()
    to_mark, active, moves = _due(session, s)
    for person in to_mark:
        person.sso_disabled_at = now
        session.add(person)
    if s["mode"] == "enforce":
        for person in active:
            person.is_disabled = True
            session.add(person)
            out.disabled.append((int(person.id), person.username, person.sso_disabled_at or now))
    for person, org in moves:
        out.moved.append((int(person.id), person.username, person.org_code or "", org))
        person.org_code = org
        session.add(person)


# ---------------------------------------------------------------------------
# An account for a person who may use the gateway and has none
# ---------------------------------------------------------------------------

def gateway_client() -> str:
    """The client whose roles let a person in: the one people sign in with
    (``KEYCLOAK_CLIENT_ID``)."""
    return keycloak.settings()["client_id"]


def access_by_roles(roles: Any, client: str) -> tuple[bool, str] | None:
    """``(lets them in, affiliation)`` from a person's roles as the detector
    lists them (``{"client_id", "name"}`` each), or None when it does not
    say: a missing list is never read as "no role". All of a person's roles
    of the client count together, and what they give is the sign-in's own
    answer (``keycloak.access_of``): no role's name is compared here."""
    if not client or not isinstance(roles, list):
        return None
    names = [
        role["name"] for role in roles
        if isinstance(role, dict) and role.get("client_id") == client and isinstance(role.get("name"), str)
    ]
    scopes, affiliation = keycloak.access_of(names)
    return bool(scopes), affiliation


def candidate(user: Any, client: str) -> Candidate | None:
    """The person as one who may get an account, or None: only somebody the
    detector lists as enabled, inside the client's scope there, with a role
    that lets them in."""
    if not isinstance(user, dict) or user.get("enabled") is not True or user.get("in_scope") is False:
        return None
    access = access_by_roles(user.get("roles"), client)
    username = _text(user.get("username"))
    if not access or not access[0] or not username:
        return None
    return Candidate(username, _text(user.get("display_name")), _text(user.get("org_code"), 128), access[1])


def provision(candidates: list[Candidate], s: dict[str, Any] | None = None) -> list[str]:
    """Make an account for each candidate who has none, as their first
    sign-in would (``auth._sync_user``, the one place accounts are made), and
    say so in the audit log. Returns the usernames made. Blocking, with its
    own session; never raises: an account not made now is made by the next
    read, or by the person's sign-in.

    The name is the lower-case one, which is what Keycloak signs a person in
    as. A name any account already has, in any spelling, is left alone: a
    person's own account, or a service account a person must never become.
    """
    if not candidates:
        return []
    made: list[str] = []
    try:
        s = s or settings()
        with Session(engine) as session:
            taken = {name.strip().lower() for name in session.exec(select(User.username)).all()}
            for person in candidates:
                name = person.username.strip().lower()
                if not name or name in taken:
                    continue
                taken.add(name)
                org = "" if person.org_code.strip().lower() in s["leaver_org_codes"] else person.org_code.strip()
                try:
                    account = auth._sync_user(
                        session, name, person.display_name, org,
                        affiliation=person.affiliation, source="the AD detector (holds a role in the directory)",
                    )
                except IntegrityError:
                    session.rollback()  # made by a sign-in a moment ago
                    continue
                audit.record_job(
                    JOB_NAME, user_id=int(account.id), username=account.username, created=True,
                    reason="holds a role of the gateway's client in the directory",
                    org_code=account.org_code, affiliation=account.affiliation,
                )
                made.append(account.username)
    except Exception as exc:
        logger.error("AD detector | accounts could not be made ({}); {} were", type(exc).__name__, len(made))
    if made:
        logger.warning("AD detector | {} account(s) made for people who hold a role: {}", len(made),
                       ", ".join(made[:50]) + (" ..." if len(made) > 50 else ""))
    return made


# ---------------------------------------------------------------------------
# A resync: the detector sending everybody again
# ---------------------------------------------------------------------------

def _sync_id(event: dict) -> str:
    sync_id = _text(event.get("sync_id"), 64)
    if not sync_id:
        raise _Invalid("sync_id")
    return sync_id


def _sync_started(session: Session, event: dict, now: datetime) -> str:
    sync_id = _sync_id(event)
    users = _dict(_dict(event.get("resources"), "resources").get("users"), "resources.users")
    total = users.get("total")
    if type(total) is not int or total < 0:
        raise _Invalid("resources.users.total")
    row = session.get(AdDetectorSync, sync_id) or AdDetectorSync(sync_id=sync_id)
    row.started_at, row.users_total, row.completed_at, row.aligned = now, total, None, False
    session.add(row)
    return f"{total} people announced"


def _sync_completed(session: Session, event: dict, now: datetime) -> str:
    """Whether the resync was seen whole, and if it was, the people the
    gateway knew who were not in it: deleted while events were not arriving.
    Without a start that was seen and as many people as it announced,
    nothing is concluded from who is missing."""
    sync_id = _sync_id(event)
    row = session.get(AdDetectorSync, sync_id)
    if row is None:
        return "its start was not seen: nothing is concluded from it"
    session.flush()
    seen = int(session.exec(
        select(func.count()).select_from(AdDetectorUser).where(AdDetectorUser.sync_id == sync_id)
    ).one())
    row.completed_at, row.users_seen = now, seen
    row.aligned = row.users_total > 0 and seen == row.users_total
    row.absent = 0
    if row.aligned:
        # Someone an event named since the resync began is current, in it or not.
        absent = session.exec(select(AdDetectorUser).where(
            AdDetectorUser.sync_id != sync_id, AdDetectorUser.state != DELETED, AdDetectorUser.seen_at < row.started_at,
        )).all()
        row.absent = len(absent)
        for person in absent:
            person.state = DELETED
            session.add(person)
        if absent:
            logger.warning("AD detector | resync {}: {} people the gateway knew are not in it and are taken as deleted",
                           sync_id, len(absent))
    else:
        logger.warning("AD detector | resync {} was not seen whole: {} of {} people; nothing is concluded from it",
                       sync_id, seen, row.users_total)
    session.add(row)
    if not row.aligned:
        return f"not seen whole: {seen} of {row.users_total} people; nothing is concluded from it"
    return f"seen whole: {seen} people" + (f"; {row.absent} not in it, taken as deleted" if row.absent else "")


def _prune(session: Session, now: datetime) -> None:
    """Drop the event ids too old to matter, about hourly per worker."""
    global _last_prune
    with _prune_lock:
        if time.monotonic() - _last_prune < _PRUNE_EVERY_S and _last_prune:
            return
        _last_prune = time.monotonic()
    session.exec(sa.delete(AdDetectorEvent).where(  # type: ignore[call-overload]
        AdDetectorEvent.received_at < now - timedelta(days=KEEP_EVENTS_DAYS)
    ))


# ---------------------------------------------------------------------------
# For the admin page
# ---------------------------------------------------------------------------

def _latest(session: Session, kind: str) -> AdDetectorEvent | None:
    return session.exec(
        select(AdDetectorEvent).where(AdDetectorEvent.type == kind)
        .order_by(AdDetectorEvent.received_at.desc()).limit(1)  # type: ignore[attr-defined]
    ).first()


def status(session: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """What the admin's Status tab says of it, read from the tables as they
    are: nothing here is stored, so each line goes when its cause does."""
    s = settings()
    reason = unavailable_reason(s)
    out: dict[str, Any] = {
        "asked": s["enabled"], "reason": reason or "", "mode": s["mode"], "mode_invalid": s["mode_invalid"],
        "last_event_at": None, "people": 0, "off_since": None, "removed_at": None, "gap": None,
        "sync": None, "renamed": [], "refused": [],
    }
    if reason is not None:
        return out
    now = now or _utcnow()
    out["last_event_at"] = session.exec(select(func.max(AdDetectorEvent.received_at))).one()
    out["refused"] = refusals(session, taken_at=out["last_event_at"], now=now)
    out["people"] = int(session.exec(select(func.count()).select_from(AdDetectorUser)).one())

    off, on, gone = _latest(session, "webhook.disabled"), _latest(session, "webhook.enabled"), _latest(session, "webhook.removed")
    newest = max((e.received_at for e in (off, on) if e is not None), default=None)
    if gone is not None and (newest is None or gone.received_at >= newest):
        out["removed_at"] = gone.received_at
    elif off is not None and (on is None or on.received_at < off.received_at):
        out["off_since"] = off.received_at
    elif on is not None:
        whole = session.exec(select(func.max(AdDetectorSync.completed_at)).where(AdDetectorSync.aligned == True)).one()  # noqa: E712
        if whole is None or whole < on.received_at:
            out["gap"] = {"from": on.detail or (off.received_at.isoformat() + "Z" if off else ""), "until": on.received_at}

    sync = session.exec(select(AdDetectorSync).order_by(AdDetectorSync.started_at.desc()).limit(1)).first()  # type: ignore[attr-defined]
    if sync is not None:
        out["sync"] = {
            "started_at": sync.started_at, "completed_at": sync.completed_at, "aligned": sync.aligned,
            "users_total": sync.users_total, "users_seen": sync.users_seen,
            "absent": sync.absent,
        }

    # An account that still carries the name a person had before a rename.
    current = {row.username.strip().lower() for row in session.exec(select(AdDetectorUser)).all()}
    for row in session.exec(select(AdDetectorUser).where(AdDetectorUser.renamed_from != "")).all():
        old = row.renamed_from.strip().lower()
        if old in current:
            continue
        account = _person(session, old)
        if account is not None and not account.is_disabled:
            out["renamed"].append({"from": account.username, "to": row.username})
    return out


def changes(session: Session, *, show: str = "accounts", limit: int = CHANGES_SHOWN) -> list[dict[str, Any]]:
    """The events taken, newest first, for the admin's AD detector page:
    ``{at, type, label, username, detail, account}``. ``show`` narrows them
    (``SHOW``): events about a person who has an account here, about any
    person, or everything taken. ``account`` is the person's account as it
    is now (``{id, username, is_disabled, marked}``), or None. Reads only."""
    query = select(AdDetectorEvent)
    if show != "all":
        query = query.where(AdDetectorEvent.username != "")
    if show == "accounts":
        query = query.where(func.lower(AdDetectorEvent.username).in_(
            select(func.lower(User.username)).where(~service_account_clause())
        ))
    rows = session.exec(
        query.order_by(AdDetectorEvent.received_at.desc(), AdDetectorEvent.id).limit(limit)  # type: ignore[attr-defined]
    ).all()
    accounts: dict[str, User | None] = {}
    out = []
    for row in rows:
        name = row.username.strip().lower()
        if name and name not in accounts:
            accounts[name] = _person(session, name)
        account = accounts.get(name) if name else None
        out.append({
            "at": row.received_at, "type": row.type, "label": EVENT_LABELS.get(row.type, row.type),
            "username": row.username, "detail": row.detail,
            "account": None if account is None else {
                "id": int(account.id), "username": account.username, "is_disabled": bool(account.is_disabled),
                "marked": account.sso_disabled_at is not None,
            },
        })
    return out


def left(session: Session) -> list[dict[str, Any]]:
    """The accounts of the people the directory reports disabled or deleted,
    those still active first: ``{id, username, display_name, state,
    marked_at, is_disabled}``. In ``monitor`` the active ones are the
    admin's to disable. Reads only; never a service account."""
    verdicts = _verdicts(session)
    if not any(state != ENABLED for state, _ in verdicts.values()):
        return []
    out = []
    for person in session.exec(select(User).where(~service_account_clause()).order_by(User.username)).all():
        state, _ = verdicts.get(person.username.strip().lower(), (ENABLED, ""))
        if state != ENABLED:
            out.append({
                "id": int(person.id), "username": person.username, "display_name": person.display_name or "",
                "state": state, "marked_at": person.sso_disabled_at, "is_disabled": bool(person.is_disabled),
            })
    return sorted(out, key=lambda entry: entry["is_disabled"])


# ---------------------------------------------------------------------------
# The detector's API (the role check's job, the scripts, the admin's resync
# button and the on-behalf lookup of one person: nothing else asks it)
# ---------------------------------------------------------------------------

def missing_for_api(s: dict[str, Any] | None = None) -> list[str]:
    """Names of the settings a call to the detector's API cannot do without."""
    s = s or settings()
    names = {
        "keycloak_url": "AD_DETECTOR_KEYCLOAK_URL",
        "client_id": "AD_DETECTOR_KEYCLOAK_CLIENT_ID",
        "client_secret": "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET",
        "api_url": "AD_DETECTOR_API_URL",
    }
    return [name for key, name in names.items() if not s[key]]


def api_sign_in(s: dict[str, Any] | None = None, *, http: httpx.Client | None = None) -> str:
    """An access token of the module's own Keycloak client
    (``AD_DETECTOR_KEYCLOAK_*``, client credentials), which is who the
    detector's API knows the gateway as. Blocking. Raises ``DirectoryError``;
    a refusal is its status, never Keycloak's answer (the body of a failed
    token request may echo the client's credentials back). ``http`` is a
    caller's own client (the on-behalf lookup's, with its short timeout),
    left open."""
    s = s or settings()
    try:
        with _client(s, http) as client:
            resp = client.post(
                f"{s['keycloak_url']}/protocol/openid-connect/token",
                data={"grant_type": "client_credentials", "client_id": s["client_id"], "client_secret": s["client_secret"]},
            )
    except httpx.HTTPError as exc:
        raise DirectoryError(f"Keycloak not reached: {type(exc).__name__}") from exc
    if resp.status_code >= 400:
        raise DirectoryError(f"Keycloak refused the client's sign-in: HTTP {resp.status_code}")
    try:
        token = resp.json().get("access_token")
    except (ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise DirectoryError("Keycloak gave the client no access token")
    return token


def api_verify(s: dict[str, Any]) -> Any:
    """What a request to the detector's API or the module's Keycloak verifies
    the server's certificate with: ``AD_DETECTOR_CA_FILE``, else the system's."""
    return ssl.create_default_context(cafile=s["ca_file"]) if s["ca_file"] else True


def _api_http(s: dict[str, Any]) -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT_S, verify=api_verify(s))


@contextmanager
def _client(s: dict[str, Any], http: httpx.Client | None) -> Iterator[httpx.Client]:
    """The caller's own client, left open for its next call, or one of the
    module's for this call alone."""
    if http is not None:
        yield http
        return
    with _api_http(s) as own:
        yield own


def api_call(
    method: str, path: str, token: str, s: dict[str, Any] | None = None, *,
    http: httpx.Client | None = None, **params: Any,
) -> tuple[int, Any]:
    """One call to the detector's API: ``(status, JSON or None)``. Blocking.
    Raises ``DirectoryError`` when it was not reached; a refusal is a status
    for the caller to read, and its body is never passed on. ``http`` is a
    caller's own client, left open."""
    s = s or settings()
    try:
        with _client(s, http) as client:
            resp = client.request(method, f"{s['api_url']}/{path.lstrip('/')}", params=params or None,
                                  headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        # httpx timeouts stringify to nothing: the type is the message.
        raise DirectoryError(f"the detector's API was not reached: {type(exc).__name__}") from exc
    try:
        body = resp.json() if resp.status_code < 400 else None
    except ValueError:
        body = None
    return resp.status_code, body


# The keys a page of the API's answer may hold its list under.
_LIST_KEYS = ("users", "items", "data", "results")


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


def missing_for_resync(s: dict[str, Any] | None = None) -> list[str]:
    """Names of the settings a resync cannot be asked for without."""
    s = s or settings()
    return [*missing_for_api(s), *(["AD_DETECTOR_WEBHOOK_NAME"] if not s["webhook_name"] else [])]


def resync(s: dict[str, Any] | None = None) -> dict[str, Any]:
    """Ask the detector to send everybody again to this gateway's webhook.
    Blocking. Raises ``DirectoryError``. Called only when an admin asks:
    the script, or the button of the admin's AD detector page."""
    s = s or settings()
    missing = missing_for_resync(s)
    if missing:
        raise DirectoryError("not set: " + ", ".join(missing))
    status_code, body = api_call("POST", f"webhooks/{s['webhook_name']}/resync", api_sign_in(s), s)
    if status_code != 202 or not isinstance(body, dict):
        raise DirectoryError(f"the detector refused the resync: HTTP {status_code}")
    return body
