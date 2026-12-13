"""A person an application names who has no gateway account yet: ask
Keycloak whether they are someone who may use the gateway.

A service account that acts for its users names the person in
``X-On-Behalf-Of`` (``app/core/deps.py``). A name the gateway has no account
for used to be a 403 until that person had signed in to the dashboard once:
the first sign-in was the proof that they are one of the company's people.
With ``ON_BEHALF_LOOKUP_ENABLED`` on (``.env``; off by default) the gateway
asks Keycloak instead, once, and makes the account when Keycloak says all
three of:

- it knows a user of exactly that name,
- the user is enabled,
- the user holds a role of the gateway's client that lets them in (a role
  of ``KEYCLOAK_USER_ROLES``, ``KEYCLOAK_SUBSIDIARY_ROLES`` or
  ``KEYCLOAK_ADMIN_ROLES``; ``keycloak.access_of``), directly, through a
  group or through a composite role.

That is what a first sign-in would have required. What it proves is less:
Keycloak says the name is one of the company's people, not that this person
is at the application's keyboard. The name stays the application's word
(see *Acting for a user* in .claude/rules/acting-for-a-user.md), and with this on a service account's
key can spend the daily limit of anyone who may use the gateway, not only of
the people who already have an account.

It reads with the leaver check's read-only client (``OFFBOARDING_KEYCLOAK_*``
in ``app/services/offboarding.py``: ``view-users``, and for the roles
``view-clients``), whether or not the leaver check itself is on, and it
needs sign-in to be Keycloak: the account it makes is the one that person's
sign-in will find, under the same username.

This is the one read of Keycloak's Admin API on the request path, so it is
kept from hurting the rest:

- only for a name with no account, so once per person: from then on the
  account is there and Keycloak is not asked;
- an answer that is not "yes" is remembered per worker for
  ``NEGATIVE_TTL_S``, so a misspelt name costs one read, not one a request;
- a short timeout, at most ``MAX_CONCURRENT`` reads at a time and
  ``MAX_PER_MINUTE`` a minute per worker, and after a failed read none for
  ``BREAKER_S``: the reads run in the threads every API request
  authenticates in, and a Keycloak that hangs must not be able to fill them;
- whatever goes wrong, nobody is provisioned: the request is refused, as it
  was before this existed.

Knows no request and no database: ``deps._on_behalf_of`` closes its session
before it asks (no pooled connection is held while Keycloak answers) and
makes the account itself, through ``auth._sync_user``.
"""

from __future__ import annotations

import os
import ssl
import threading
import time
from typing import Any, NamedTuple

import httpx

from app.core import auth, keycloak
from app.core.logger import logger
from app.services import offboarding

_SWITCH = "ON_BEHALF_LOOKUP_ENABLED"
_TRUE = frozenset({"1", "true", "on", "yes"})

# Seconds for one HTTP call to Keycloak. A lookup is up to four of them.
_TIMEOUT_S = 4.0
# How long a "no" is remembered, per worker. Also how long a person who was
# just given the role may have to wait.
NEGATIVE_TTL_S = 300.0
# After a read that failed, none is tried for this long.
BREAKER_S = 30.0
MAX_CONCURRENT = 2
MAX_PER_MINUTE = 30
_CACHE_MAX = 2000

# What Keycloak said of a name.
FOUND = "found"
UNKNOWN = "unknown"          # no user of that name
SPELLING = "spelling"        # a user whose name differs in capitals
DISABLED = "disabled"        # the user's sign-in is disabled
NO_ROLE = "no_role"          # holds no role that lets them use the gateway
UNAVAILABLE = "unavailable"  # Keycloak could not be asked: not an answer


class Verdict(NamedTuple):
    status: str
    username: str = ""        # as Keycloak spells it
    display_name: str = ""
    org_code: str = ""
    affiliation: str = ""
    detail: str = ""          # for the log and the check script; never a body or a secret

    @property
    def found(self) -> bool:
        return self.status == FOUND


class LookupFailed(RuntimeError):
    """Keycloak could not be read, or its answer cannot be relied on."""


# ---------------------------------------------------------------------------
# Settings (.env only)
# ---------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    """Read from the environment on each call. The connection is the leaver
    check's (``offboarding.settings``); the client whose roles are read is
    the one people sign in with (``KEYCLOAK_CLIENT_ID``)."""
    return {
        **offboarding.settings(),
        "enabled": os.getenv(_SWITCH, "").strip().lower() in _TRUE,
        "gateway_client": keycloak.settings()["client_id"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why nobody is looked up, or None when the lookup works. Anything
    that is not clearly "on and able to work" is off: a name with no
    account is then refused, as before this existed."""
    s = s or settings()
    if not s["enabled"]:
        return f"{_SWITCH} is not on"
    if auth.sso_provider() != "keycloak":
        return "sign-in is not Keycloak (SSO_PROVIDER)"
    missing = offboarding.missing_settings(s)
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
                "On-behalf lookup: a named user without an account is looked up at Keycloak | "
                "client={} roles of={}", s["client_id"], s["gateway_client"],
            )
        elif s["enabled"]:
            logger.error("On-behalf lookup: {} is on but nobody is looked up: {}", _SWITCH, reason)
    except Exception as exc:
        logger.error("On-behalf lookup: the settings could not be read ({}); nobody is looked up", type(exc).__name__)


# ---------------------------------------------------------------------------
# Asking Keycloak
# ---------------------------------------------------------------------------

def _http(s: dict[str, Any]) -> httpx.Client:
    verify: Any = ssl.create_default_context(cafile=s["ca_file"]) if s["ca_file"] else True
    return httpx.Client(timeout=_TIMEOUT_S, verify=verify)


# The gateway client's internal id at Keycloak, which the role read is
# addressed by: (realm URL, client id) -> id. It does not change while the
# client exists; a failed role read forgets it.
_client_ids: dict[tuple[str, str], str] = {}

_CLIENT_REFUSALS = {
    403: (
        "the checking client may not read clients: give its service account "
        "realm-management → view-clients (the roles of a user are read per client)"
    ),
}


def _gateway_client_id(http: httpx.Client, base: str, auth_header: dict[str, str], s: dict[str, Any]) -> str:
    key = (s["realm_url"], s["gateway_client"])
    known = _client_ids.get(key)
    if known:
        return known
    resp = http.get(f"{base}/clients", params={"clientId": s["gateway_client"]}, headers=auth_header)
    if resp.status_code in _CLIENT_REFUSALS:
        raise LookupFailed(_CLIENT_REFUSALS[resp.status_code])
    rows = offboarding._json(resp, "the gateway's client", admin_api=True)
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get("clientId") == s["gateway_client"] and isinstance(row.get("id"), str):
            _client_ids[key] = row["id"]
            return row["id"]
    raise LookupFailed(
        f"Keycloak shows the checking client no client '{s['gateway_client']}' (KEYCLOAK_CLIENT_ID): "
        "give its service account realm-management → view-clients"
    )


def ask(username: str, s: dict[str, Any] | None = None) -> Verdict:
    """Ask Keycloak about one username. Blocking; no cache and no limit
    (``resolve`` has those). Raises ``LookupFailed`` whenever the answer
    cannot be relied on; a verdict is only ever what Keycloak said."""
    s = s or settings()
    missing = offboarding.missing_settings(s)
    if missing:
        raise LookupFailed("not set: " + ", ".join(missing))
    try:
        base = offboarding.admin_url(s["realm_url"])
        with _http(s) as http:
            auth_header = offboarding.sign_in(http, s)
            rows = offboarding._json(
                http.get(f"{base}/users", params={"username": username, "exact": "true", "max": 5}, headers=auth_header),
                "the user", admin_api=True,
            )
            if not isinstance(rows, list):
                raise LookupFailed("Keycloak's answer to the user is not a list")
            # ``exact`` is Keycloak's own, and an older server ignores it
            # (the name is then a search): the field decides, not the query.
            users = [r for r in rows if isinstance(r, dict) and isinstance(r.get("username"), str)]
            row = next((r for r in users if r["username"] == username), None)
            if row is None:
                other = next((r for r in users if r["username"].lower() == username.lower()), None)
                if other is not None:
                    return Verdict(SPELLING, username=other["username"],
                                   detail=f"Keycloak knows this user as '{other['username']}'")
                return Verdict(UNKNOWN, detail="Keycloak knows no user of that name")
            if not isinstance(row.get("enabled"), bool) or not isinstance(row.get("id"), str) or not row["id"]:
                # Without the field a disabled user could not be told apart.
                raise LookupFailed("the user in Keycloak's answer has no 'enabled' field or no id")
            if row["enabled"] is False:
                return Verdict(DISABLED, username=row["username"], detail="the user's sign-in is disabled at Keycloak")

            client_id = _gateway_client_id(http, base, auth_header, s)
            # The effective roles: held directly, through a group or through
            # a composite role, as a token of this person would carry them.
            resp = http.get(
                f"{base}/users/{row['id']}/role-mappings/clients/{client_id}/composite", headers=auth_header,
            )
            if resp.status_code == 404:
                # The client was made again under the same name: look it up
                # afresh next time.
                _client_ids.pop((s["realm_url"], s["gateway_client"]), None)
            roles = offboarding._json(resp, "the user's roles", admin_api=True)
            if not isinstance(roles, list):
                raise LookupFailed("Keycloak's answer to the user's roles is not a list")
            names = [r["name"] for r in roles if isinstance(r, dict) and isinstance(r.get("name"), str)]
            scopes, affiliation = keycloak.access_of(names)
            if not scopes:
                return Verdict(
                    NO_ROLE, username=row["username"],
                    detail=f"holds no role of '{s['gateway_client']}' that lets a person use the gateway",
                )
            attrs = row.get("attributes")
            display = " ".join(
                part.strip() for part in (row.get("firstName"), row.get("lastName"))
                if isinstance(part, str) and part.strip()
            )
            org = offboarding._first(attrs.get(s["org_attr"])) if s["org_attr"] and isinstance(attrs, dict) else ""
            return Verdict(FOUND, username=row["username"], display_name=display, org_code=org,
                           affiliation=affiliation, detail="enabled, with a role that lets them in")
    except offboarding.OffboardingError as exc:
        raise LookupFailed(str(exc)) from exc
    except httpx.HTTPError as exc:
        # httpx timeouts stringify to nothing: the type is the message.
        raise LookupFailed(f"Keycloak not reached: {type(exc).__name__}") from exc


# ---------------------------------------------------------------------------
# What the request path calls: the same, bounded
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
_negative: dict[str, tuple[float, Verdict]] = {}   # username -> (until, what Keycloak said)
_recent: list[float] = []                          # when the last reads started (monotonic)
_down_until = 0.0
# For the admin page (``status``): when Keycloak last answered a lookup, and
# the last read that failed with what was wrong (monotonic; None = never).
_answered_at: float | None = None
_failed: tuple[float, str] | None = None


def reset() -> None:
    """Forget everything remembered (tests)."""
    global _down_until, _answered_at, _failed
    with _lock:
        _negative.clear()
        _recent.clear()
        _client_ids.clear()
        _down_until = 0.0
        _answered_at = None
        _failed = None


def _unavailable(why: str) -> Verdict:
    return Verdict(UNAVAILABLE, detail=why)


def resolve(username: str) -> Verdict:
    """What Keycloak says of ``username``, for the request path: remembered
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
                return _unavailable("Keycloak was not reached a moment ago")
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
        # Any verdict is Keycloak's answer: the connection worked.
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
    """What the admin page shows (*Keycloak connections*): whether the
    lookup was asked for, why it cannot work when it cannot, and how this
    worker's last reads went. It asks Keycloak nothing and never raises;
    each worker remembers its own.

    ``asked``: the switch is on. ``reason``: why nobody is looked up ("" when
    it works). ``answered_s_ago``: seconds since Keycloak last answered a
    lookup, whatever it said. ``failed_s_ago`` / ``failure``: set while the
    newest read is one that failed. ``paused``: no read is tried right now
    (``BREAKER_S`` after a failed one).
    """
    out: dict[str, Any] = {
        "asked": False, "reason": "", "answered_s_ago": None, "failed_s_ago": None, "failure": "", "paused": False,
    }
    try:
        s = settings()
        out["asked"] = bool(s["enabled"])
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
