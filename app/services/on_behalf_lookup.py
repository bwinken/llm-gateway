"""A person an application names who has no gateway account yet: ask the
directory's change detector whether they are someone who may use the gateway.

A service account that acts for its users names the person in
``X-On-Behalf-Of`` (``app/core/deps.py``). A name the gateway has no account
for used to be a 403 until that person had signed in to the dashboard once:
the first sign-in was the proof that they are one of the company's people.
With ``ON_BEHALF_LOOKUP_ENABLED`` on (``.env``; off by default) the gateway
asks the AD detector's API instead (``GET users?username=``,
``app/services/ad_detector.py``), once, and makes the account when the
detector lists exactly one person of that name who is

- enabled,
- inside what the detector shows the gateway's client, and
- holding a role of the gateway's client that lets them in (a role of
  ``KEYCLOAK_USER_ROLES``, ``KEYCLOAK_SUBSIDIARY_ROLES`` or
  ``KEYCLOAK_ADMIN_ROLES``; ``ad_detector.access_by_roles``, which is the
  sign-in's own ``keycloak.access_of``).

That is the test a resync and the role check make an account by
(``ad_detector.candidate``), asked for one person at the moment an
application names them. What it proves is less than a sign-in: the directory
says the name is one of the company's people, not that this person is at the
application's keyboard. The name stays the application's word (see *Acting
for a user* in .claude/rules/acting-for-a-user.md), and with this on a
service account's key can spend the daily limit of anyone who may use the
gateway, not only of the people who already have an account.

It depends on the AD detector module (the owner's decision, 2026-12-21; it
read Keycloak's Admin API with the leaver check's client before): it works
only while the module is served and the detector's API is set, and it asks
as the module's own client (``AD_DETECTOR_KEYCLOAK_*``). Nothing of the
leaver check's (``OFFBOARDING_KEYCLOAK_*``) is read. The account is made
under the lower-case name, which is what Keycloak signs the person in as,
so their sign-in finds it.

This is the one call to the detector's API on the request path, so it is
kept from hurting the rest:

- only for a name with no account, so once per person: from then on the
  account is there and the detector is not asked;
- an answer that is not "yes" is remembered per worker for
  ``NEGATIVE_TTL_S``, so a misspelt name costs one read, not one a request;
- a short timeout of its own (the module's other calls wait longer), at
  most ``MAX_CONCURRENT`` reads at a time and ``MAX_PER_MINUTE`` a minute
  per worker, and after a failed read none for ``BREAKER_S``: the reads run
  in the threads every API request authenticates in, and a detector that
  hangs must not be able to fill them;
- whatever goes wrong, nobody is provisioned: the request is refused, as it
  was before this existed.

Knows no request and no database: ``deps._on_behalf_of`` closes its session
before it asks (no pooled connection is held while the detector answers) and
makes the account itself, through ``auth._sync_user``.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, NamedTuple

import httpx

from app.core.logger import logger
from app.services import ad_detector

_SWITCH = "ON_BEHALF_LOOKUP_ENABLED"
_TRUE = frozenset({"1", "true", "on", "yes"})

# Seconds for one HTTP call. A lookup is two of them: the module's client
# signs in at Keycloak, then the detector's API is asked.
_TIMEOUT_S = 4.0
# How many people of one name the API is asked for: one is an answer, two is
# an answer that cannot be relied on.
_MATCHES = 5
# How long a "no" is remembered, per worker. Also how long a person who was
# just given the role may have to wait.
NEGATIVE_TTL_S = 300.0
# After a read that failed, none is tried for this long.
BREAKER_S = 30.0
MAX_CONCURRENT = 2
MAX_PER_MINUTE = 30
_CACHE_MAX = 2000

# What the directory said of a name.
FOUND = "found"
UNKNOWN = "unknown"          # no person of that name
SPELLING = "spelling"        # the name is spelt with capitals; the account's is lower-case
DISABLED = "disabled"        # the person is disabled in the directory
NO_ROLE = "no_role"          # holds no role that lets them use the gateway
UNAVAILABLE = "unavailable"  # the detector could not be asked: not an answer


class Verdict(NamedTuple):
    status: str
    username: str = ""        # the account's name: the directory's, in lower case
    display_name: str = ""
    org_code: str = ""
    affiliation: str = ""
    detail: str = ""          # for the log and the check script; never a body or a secret

    @property
    def found(self) -> bool:
        return self.status == FOUND


class LookupFailed(RuntimeError):
    """The detector could not be asked, or its answer cannot be relied on."""


# ---------------------------------------------------------------------------
# Settings (.env only)
# ---------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    """Read from the environment on each call. The connection is the AD
    detector module's own (``ad_detector.settings``, whose ``enabled`` is the
    module's switch); ``lookup`` is this feature's. The client whose roles
    count is the one people sign in with (``KEYCLOAK_CLIENT_ID``)."""
    return {
        **ad_detector.settings(),
        "lookup": os.getenv(_SWITCH, "").strip().lower() in _TRUE,
        "gateway_client": ad_detector.gateway_client(),
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why nobody is looked up, or None when the lookup works. Anything
    that is not clearly "on and able to work" is off: a name with no
    account is then refused, as before this existed."""
    s = s or settings()
    if not s["lookup"]:
        return f"{_SWITCH} is not on"
    reason = ad_detector.unavailable_reason(s)
    if reason is not None:
        return f"the AD detector module is not served ({reason})"
    missing = ad_detector.missing_for_api(s)
    if missing:
        return "not set: " + ", ".join(missing)
    return None


def is_enabled() -> bool:
    try:
        return unavailable_reason() is None
    except Exception:
        return False


def log_status() -> None:
    """One line at startup. Called from the lifespan, so it never raises: a
    setting that cannot work leaves on-behalf as it was, it does not stop
    the start."""
    try:
        s = settings()
        reason = unavailable_reason(s)
        if reason is None:
            logger.info(
                "On-behalf lookup: a named user without an account is looked up at the AD detector's API | "
                "client={} roles of={}", s["client_id"], s["gateway_client"],
            )
        elif s["lookup"]:
            logger.error("On-behalf lookup: {} is on but nobody is looked up: {}", _SWITCH, reason)
    except Exception as exc:
        logger.error("On-behalf lookup: the settings could not be read ({}); nobody is looked up", type(exc).__name__)


# ---------------------------------------------------------------------------
# Asking the detector
# ---------------------------------------------------------------------------

def _http(s: dict[str, Any]) -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT_S, verify=ad_detector.api_verify(s))


_REFUSALS = {
    401: "the detector's API does not take the module's client's token (HTTP 401)",
    403: "the detector's API does not let the module's client read people (HTTP 403)",
    404: "nothing at AD_DETECTOR_API_URL answers for people (HTTP 404)",
    429: "the detector's API was asked too often just now (HTTP 429)",
}


def ask(username: str, s: dict[str, Any] | None = None) -> Verdict:
    """Ask the detector's API about one username. Blocking; no cache and no
    limit (``resolve`` has those). Raises ``LookupFailed`` whenever the
    answer cannot be relied on; a verdict is only ever what the directory
    said."""
    s = s or settings()
    missing = ad_detector.missing_for_api(s)
    if missing:
        raise LookupFailed("not set: " + ", ".join(missing))
    try:
        with _http(s) as http:
            token = ad_detector.api_sign_in(s, http=http)
            status_code, body = ad_detector.api_call(
                "GET", "users", token, s, http=http, username=username, limit=_MATCHES,
            )
    except ad_detector.DirectoryError as exc:
        raise LookupFailed(str(exc)) from exc
    except httpx.HTTPError as exc:
        # httpx timeouts stringify to nothing: the type is the message.
        raise LookupFailed(f"the detector's API was not reached: {type(exc).__name__}") from exc
    if status_code != 200:
        raise LookupFailed(_REFUSALS.get(status_code, f"the detector's API refused the lookup (HTTP {status_code})"))
    people = ad_detector.people_of(body)
    if people is None:
        raise LookupFailed("the detector's answer holds no list of people")
    # The field decides, not the query: an API that matched by a part of the
    # name, or ignored the filter, must find nobody by it.
    wanted = username.strip().lower()
    same = [
        entry for entry in people
        if isinstance(entry, dict) and isinstance(entry.get("username"), str)
        and entry["username"].strip().lower() == wanted
    ]
    if not wanted or not same:
        return Verdict(UNKNOWN, detail="the directory lists no person of that name")
    if len(same) > 1:
        # Two people of one name: whose account it would be cannot be said.
        raise LookupFailed("the detector lists more than one person of that name")
    entry = same[0]
    if username != wanted:
        # The account is the lower-case name (what Keycloak signs a person in
        # as): made under another spelling, the next request would miss it.
        return Verdict(SPELLING, username=wanted, detail=f"the account of this person is '{wanted}', in lower case")
    if not isinstance(entry.get("enabled"), bool):
        # Without the field a disabled person could not be told apart.
        raise LookupFailed("the person in the detector's answer has no 'enabled' field")
    if entry["enabled"] is False:
        return Verdict(DISABLED, username=wanted, detail="the person is disabled in the directory")
    if entry.get("in_scope") is False:
        return Verdict(NO_ROLE, username=wanted,
                       detail="the person is outside what the detector shows the gateway's client")
    access = ad_detector.access_by_roles(entry.get("roles"), s["gateway_client"])
    if access is None:
        # A missing list is never read as "no role", nor as one.
        raise LookupFailed("the detector's answer does not list the person's roles")
    person = ad_detector.candidate(entry, s["gateway_client"])
    if not access[0] or person is None:
        return Verdict(
            NO_ROLE, username=wanted,
            detail=f"holds no role of '{s['gateway_client']}' that lets a person use the gateway",
        )
    # The unit leavers are moved to is nobody's department (as for an account
    # a resync makes).
    org = "" if person.org_code.strip().lower() in s["leaver_org_codes"] else person.org_code.strip()
    return Verdict(FOUND, username=wanted, display_name=person.display_name, org_code=org,
                   affiliation=person.affiliation, detail="enabled, with a role that lets them in")


# ---------------------------------------------------------------------------
# What the request path calls: the same, bounded
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_negative: dict[str, tuple[float, Verdict]] = {}   # username -> (until, what the directory said)
_recent: list[float] = []                          # when the last reads started (monotonic)
_down_until = 0.0
# For the admin page (``status``): when the detector last answered a lookup, and
# the last read that failed with what was wrong (monotonic; None = never).
_answered_at: float | None = None
_failed: tuple[float, str] | None = None


def reset() -> None:
    """Forget everything remembered (tests)."""
    global _down_until, _answered_at, _failed
    with _lock:
        _negative.clear()
        _recent.clear()
        _down_until = 0.0
        _answered_at = None
        _failed = None


def _unavailable(why: str) -> Verdict:
    return Verdict(UNAVAILABLE, detail=why)


def resolve(username: str) -> Verdict:
    """What the directory says of ``username``, for the request path: remembered
    when it is a "no", bounded in how often and how many at once it asks,
    and never raising. ``UNAVAILABLE`` is not an answer about the person."""
    global _down_until, _answered_at, _failed
    try:
        s = settings()
        reason = unavailable_reason(s)
        if reason is not None:
            return _unavailable(reason)
        now = time.monotonic()
        with _lock:
            cached = _negative.get(username)
            if cached is not None:
                if cached[0] > now:
                    return cached[1]
                del _negative[username]
            if now < _down_until:
                return _unavailable("the detector was not reached a moment ago")
            while _recent and _recent[0] <= now - 60.0:
                _recent.pop(0)
            if len(_recent) >= MAX_PER_MINUTE:
                return _unavailable(f"more than {MAX_PER_MINUTE} lookups in a minute")
            if not _slots.acquire(blocking=False):
                return _unavailable("other lookups are under way")
            _recent.append(now)
        try:
            verdict = ask(username, s)
        except LookupFailed as exc:
            with _lock:
                _down_until = time.monotonic() + BREAKER_S
                _failed = (time.monotonic(), str(exc))
            logger.warning("On-behalf lookup failed: {}", exc)
            return _unavailable(str(exc))
        finally:
            _slots.release()
        # Any verdict is the detector's answer: the connection worked.
        _answered_at = time.monotonic()
        if not verdict.found:
            with _lock:
                if len(_negative) >= _CACHE_MAX:
                    _negative.clear()
                _negative[username] = (time.monotonic() + NEGATIVE_TTL_S, verdict)
        return verdict
    except Exception as exc:  # never into the request
        logger.warning("On-behalf lookup failed: {}", type(exc).__name__)
        return _unavailable(type(exc).__name__)


def status() -> dict[str, Any]:
    """What the admin's Status tab shows: whether the lookup was asked for,
    why it cannot work when it cannot, and how this worker's last reads
    went. It asks the detector nothing and never raises; each worker
    remembers its own.

    ``asked``: the switch is on. ``reason``: why nobody is looked up ("" when
    it works). ``answered_s_ago``: seconds since the detector last answered a
    lookup, whatever it said. ``failed_s_ago`` / ``failure``: set while the
    newest read is one that failed. ``paused``: no read is tried right now
    (``BREAKER_S`` after a failed one).
    """
    out: dict[str, Any] = {
        "asked": False, "reason": "", "answered_s_ago": None, "failed_s_ago": None, "failure": "", "paused": False,
    }
    try:
        s = settings()
        out["asked"] = bool(s["lookup"])
        out["reason"] = unavailable_reason(s) or ""
        now = time.monotonic()
        answered, failed = _answered_at, _failed
        if answered is not None:
            out["answered_s_ago"] = max(0.0, now - answered)
        if failed is not None and (answered is None or failed[0] > answered):
            out["failed_s_ago"] = max(0.0, now - failed[0])
            out["failure"] = failed[1]
        out["paused"] = now < _down_until
    except Exception as exc:
        out["reason"] = f"the settings could not be read ({type(exc).__name__})"
    return out
