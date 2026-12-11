"""
Keycloak as the SSO provider (``SSO_PROVIDER=keycloak``; the default is
AuthCenter, see ``app/core/auth.py``).

Only the token check differs between the two providers. ``decode`` verifies
a Keycloak access token and returns it in the shape AuthCenter's tokens
already have, so nothing above ``auth._decode_jwt`` knows which provider
signed it:

    Keycloak access token                          what the gateway reads
    ---------------------------------------------  ----------------------
    preferred_username  (KEYCLOAK_USERNAME_CLAIM)   sub           the account
    resource_access.<client>.roles                  scopes        read / admin
                                                    affiliation   parent / subsidiary
    name                                            display_name
    org_code            (KEYCLOAK_ORG_CLAIM)        org_code

What is checked:

- the signature, with the realm's own keys, fetched from its JWKS endpoint
  (they rotate; Keycloak has no key file to copy the way AuthCenter has);
- ``iss`` equals ``KEYCLOAK_ISSUER_URL`` (the realm URL) and ``exp``;
- it is an access token (``typ: Bearer``): an ID token is signed with the
  same key and names the same person, but it is the browser's proof of
  sign-in, not a permission to call anything;
- it was issued for this gateway: ``KEYCLOAK_CLIENT_ID`` is in ``aud``, or
  is the ``azp`` (a Keycloak access token names its own client in ``azp``
  and not in ``aud`` unless an audience mapper adds it).

Permissions are the **client's** roles, never realm roles: a realm-wide
role called ``admin`` is somebody else's permission for something else, and
must not open the gateway's admin pages.

Which of the client's roles give what is the site's to name, in three lists
(``role_settings``; ``.env``), because a realm's roles are named by whoever
runs the realm and get renamed:

    KEYCLOAK_ADMIN_ROLES        admin      an admin (scope ``admin``)
    KEYCLOAK_USER_ROLES         read       a person of the parent company (scope ``read``)
    KEYCLOAK_SUBSIDIARY_ROLES   (none)     a person of a subsidiary (scope ``read``)

Any role of a list counts, so a rename is a list that holds the old name and
the new one until nobody has the old one. The gateway's own two scopes stay
``read`` and ``admin``: ``access_of`` is the one place a Keycloak role
becomes one, and nothing after it knows a role's name. Parent company or
subsidiary is the person's ``affiliation``, kept on their account
(``users.affiliation``); both are let in alike.

The account is the username, as with AuthCenter, so existing accounts are
found again after the switch as long as Keycloak knows people by the same
usernames. Keycloak's own ``sub`` is a UUID and is not used.

``decode_for`` is the same check with a fuller answer, for the MCP gateway
(``app/routers/mcp_api.py``), which asks it about the gateway's own client
too: one client for the gateway, so a token the sign-in accepts is one the
MCP gateway accepts (the owner's decision, 2026-12). Signature, issuer,
expiry and type are verified by the one function both share
(``_verified_claims``), and who the token is for by the one rule
(``_issued_for``: the client in ``aud``, or as the ``azp``). What differs is
what is read from it: the answer keeps every client's roles, because which
applications the person has a role in is what the MCP gateway routes by,
and the client that signed the person in.
"""

from __future__ import annotations

import asyncio
import os
import ssl
import threading
import time
from typing import Any, NamedTuple

import httpx
import jwt

from app.core.logger import logger

# Asymmetric only. The key always comes from the JWKS and the token's ``alg``
# must be the one that key is published for, so a token cannot pick its own.
_ALGORITHMS = frozenset({
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512",
})
_LEEWAY_S = 5
_JWKS_TIMEOUT_S = 5.0
# The key set is read again after this long, so a key the realm has removed
# stops being trusted without a restart.
_KEYS_MAX_AGE_S = 600.0
# ... and at most this often, whatever arrives: a token naming a key id the
# gateway has not seen makes it look (that is how a rotated key is picked
# up), and ``POST /auth/api-key`` is reachable without a login, so without
# the pause anyone could make the gateway call Keycloak once per request.
_REFETCH_MIN_S = 30.0


def settings() -> dict[str, str]:
    """The Keycloak settings, read from the environment on each call."""
    issuer = os.getenv("KEYCLOAK_ISSUER_URL", "").strip().rstrip("/")
    return {
        # The realm URL, exactly as the tokens carry it in ``iss``:
        # https://<keycloak>/realms/<realm>
        "issuer": issuer,
        "client_id": os.getenv("KEYCLOAK_CLIENT_ID", "").strip() or "llm_gateway",
        # Only needed when the gateway reaches Keycloak at another address
        # than the one in ``iss`` (an internal name behind the public one).
        "jwks_url": os.getenv("KEYCLOAK_JWKS_URL", "").strip()
        or (f"{issuer}/protocol/openid-connect/certs" if issuer else ""),
        "username_claim": os.getenv("KEYCLOAK_USERNAME_CLAIM", "").strip() or "preferred_username",
        "org_claim": os.getenv("KEYCLOAK_ORG_CLAIM", "").strip() or "org_code",
        # PEM bundle for a Keycloak certificate signed by an internal CA.
        "ca_file": os.getenv("KEYCLOAK_CA_FILE", "").strip(),
    }


def missing_settings() -> list[str]:
    """Names of the settings Keycloak sign-in cannot work without."""
    return [] if settings()["issuer"] else ["KEYCLOAK_ISSUER_URL"]


# ---------------------------------------------------------------------------
# Which roles of the client give what
# ---------------------------------------------------------------------------

# The gateway's own two scopes: what every check after ``access_of`` reads.
SCOPE_USER = "read"
SCOPE_ADMIN = "admin"
# Whose employee a person is, by the list their role is in.
AFFILIATION_PARENT = "parent"
AFFILIATION_SUBSIDIARY = "subsidiary"
AFFILIATIONS: tuple[str, ...] = (AFFILIATION_PARENT, AFFILIATION_SUBSIDIARY)

_ROLE_SETTINGS = {
    "admin": ("KEYCLOAK_ADMIN_ROLES", ("admin",)),
    "user": ("KEYCLOAK_USER_ROLES", ("read",)),
    "subsidiary": ("KEYCLOAK_SUBSIDIARY_ROLES", ()),
}


def _role_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """A comma-separated list of role names, in the order written. Not set,
    or nothing in it, is the default: an empty value must not be "nobody is
    an admin" by a typo."""
    seen: list[str] = []
    for part in os.getenv(name, "").split(","):
        role = part.strip()
        if role and role not in seen:
            seen.append(role)
    return tuple(seen) or default


def role_settings() -> dict[str, Any]:
    """The three role lists, read from the environment on each call, and
    what is wrong with them (``problems``).

    A role may be in one list only, and a role that is in two is given the
    lesser of them: one in the admin list and in a list of users is **not**
    an admin's (a typo must not make every user an admin), and one in both
    lists of users is a subsidiary's.
    """
    lists = {key: _role_list(name, default) for key, (name, default) in _ROLE_SETTINGS.items()}
    problems: list[str] = []
    users = set(lists["user"]) | set(lists["subsidiary"])
    both = [r for r in lists["admin"] if r in users]
    if both:
        problems.append(
            f"{', '.join(both)}: in KEYCLOAK_ADMIN_ROLES and in a list of users. "
            "It is not taken as an admin's role; name it in one list only"
        )
        lists["admin"] = tuple(r for r in lists["admin"] if r not in users)
    both = [r for r in lists["user"] if r in lists["subsidiary"]]
    if both:
        problems.append(
            f"{', '.join(both)}: in KEYCLOAK_USER_ROLES and in KEYCLOAK_SUBSIDIARY_ROLES. "
            "It is taken as a subsidiary's role; name it in one list only"
        )
        lists["user"] = tuple(r for r in lists["user"] if r not in lists["subsidiary"])
    return {**lists, "problems": problems}


def access_of(roles: Any, lists: dict[str, Any] | None = None) -> tuple[list[str], str]:
    """What a person's roles of the gateway's client give: the gateway's
    scopes (``read``, ``admin``) and the person's affiliation (``parent``,
    ``subsidiary`` or, when no list of users names a role of theirs, "").

    The one place a Keycloak role's name is read. A person with a role of
    each list of users is a subsidiary's: while a role is being renamed the
    subsidiary's people still hold the old one, which is the parent
    company's list.
    """
    lists = lists or role_settings()
    held = {r for r in roles if isinstance(r, str)} if isinstance(roles, (list, tuple, set, frozenset)) else set()
    scopes: list[str] = []
    affiliation = ""
    if held.intersection(lists["subsidiary"]):
        affiliation = AFFILIATION_SUBSIDIARY
    elif held.intersection(lists["user"]):
        affiliation = AFFILIATION_PARENT
    if affiliation:
        scopes.append(SCOPE_USER)
    if held.intersection(lists["admin"]):
        scopes.append(SCOPE_ADMIN)
    return scopes, affiliation


# ---------------------------------------------------------------------------
# Signing keys
# ---------------------------------------------------------------------------

class _Keys(NamedTuple):
    url: str
    by_kid: dict[str, Any]  # kid -> jwt.PyJWK
    fetched_at: float  # time.monotonic() of the last successful read
    attempted_at: float  # ... of the last read, successful or not
    error: str = ""  # what kind of failure the last read was; "" when it worked


_NEVER = float("-inf")
# Replaced as a whole, never mutated: readers take the reference without a
# lock, so a reader on the event loop can never wait behind a fetch.
_keys = _Keys("", {}, _NEVER, _NEVER)
_fetch_lock = threading.Lock()


def _fetch_jwks(url: str, ca_file: str) -> dict:
    """GET the realm's key set. Blocking: never call it on the event loop."""
    verify: Any = ssl.create_default_context(cafile=ca_file) if ca_file else True
    resp = httpx.get(url, timeout=_JWKS_TIMEOUT_S, verify=verify)
    resp.raise_for_status()
    return resp.json()


def _parse_jwks(data: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    entries = data.get("keys") if isinstance(data, dict) else None
    for raw in entries or []:
        # A realm also publishes its encryption key (``use: enc``).
        if not isinstance(raw, dict) or not raw.get("kid") or raw.get("use") not in (None, "sig"):
            continue
        try:
            key = jwt.PyJWK.from_dict(raw)
        except Exception:
            continue  # a key type this PyJWT cannot use
        if key.algorithm_name in _ALGORITHMS:
            out[str(raw["kid"])] = key
    if not out:
        raise ValueError("no signing key in the key set")
    return out


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _failure_kind(exc: Exception) -> str:
    """A failed read in a word, for the admin page: the status Keycloak
    answered, else the exception's type. Never its text (a URL, a host)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _read_keys(previous: _Keys, s: dict[str, str]) -> _Keys:
    now = time.monotonic()
    try:
        by_kid = _parse_jwks(_fetch_jwks(s["jwks_url"], s["ca_file"]))
    except Exception as exc:
        # Keep the keys already known: Keycloak being unreachable for a
        # moment must not sign everybody out of the web UI.
        logger.error(
            "Keycloak signing keys not read | url={} error={}: {} | known_keys={}",
            s["jwks_url"], type(exc).__name__, exc, len(previous.by_kid),
        )
        return previous._replace(attempted_at=now, error=_failure_kind(exc))
    return _Keys(s["jwks_url"], by_kid, now, now)


def _signing_key(kid: str, s: dict[str, str]) -> Any | None:
    """The realm's key with this id, reading the key set when it is unknown
    or old, at most every ``_REFETCH_MIN_S``.

    Never reads on the event loop: there it answers from what is already
    known. Every caller that decides something runs in a threadpool thread
    (``get_web_user``, ``POST /auth/api-key``); ``AuditMiddleware`` names its
    actor on the loop, after the handler has checked the same token.
    """
    global _keys
    keys = _keys
    if keys.url != s["jwks_url"]:
        keys = _Keys(s["jwks_url"], {}, _NEVER, _NEVER)

    def due(k: _Keys) -> bool:
        now = time.monotonic()
        wanted = kid not in k.by_kid or now - k.fetched_at > _KEYS_MAX_AGE_S
        return wanted and now - k.attempted_at >= _REFETCH_MIN_S

    if due(keys) and not _on_event_loop():
        with _fetch_lock:
            # Another thread may have read them while this one waited.
            if _keys.url == s["jwks_url"]:
                keys = _keys
            if due(keys):
                keys = _keys = _read_keys(keys, s)
    return keys.by_kid.get(kid)


def reset_keys() -> None:
    """Forget the cached keys (tests)."""
    global _keys
    _keys = _Keys("", {}, _NEVER, _NEVER)


def keys_status() -> dict[str, Any]:
    """What this worker knows of the realm's signing keys, for the admin
    page (*Keycloak connections*). It reads what is already here and asks
    Keycloak nothing; each worker has its own.

    ``known``: how many keys are trusted now. ``read_s_ago``: seconds since
    the last read that worked (None: never). ``failed_s_ago`` / ``error``:
    set while the newest read is one that failed, in which case the keys
    read before it are still the ones used.
    """
    keys = _keys
    now = time.monotonic()
    failed = keys.attempted_at > keys.fetched_at
    return {
        "known": len(keys.by_kid),
        "read_s_ago": None if keys.fetched_at == _NEVER else max(0.0, now - keys.fetched_at),
        "failed_s_ago": max(0.0, now - keys.attempted_at) if failed else None,
        "error": keys.error if failed else "",
    }


# ---------------------------------------------------------------------------
# Token check
# ---------------------------------------------------------------------------

def _text(value: Any) -> str:
    """A claim as text. A multivalued user attribute arrives as a list."""
    if isinstance(value, list):
        value = value[0] if value else ""
    return value.strip() if isinstance(value, str) else ""


def _issued_for(claims: dict, client_id: str) -> bool:
    return client_id in _audiences(claims) or claims.get("azp") == client_id


def _verified_claims(token: str, s: dict[str, str]) -> dict | None:
    """The claims of a token the realm signed: signature, issuer, expiry,
    and that it is an access token. Who it was issued for is the caller's
    question, and both callers ask ``_issued_for`` (``decode`` for this
    gateway's client; ``decode_for`` for the client it is given, which the
    MCP gateway makes the same one)."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        logger.warning("JWT validation failed: {}", e)
        return None
    kid = header.get("kid")
    key = _signing_key(kid, s) if isinstance(kid, str) and kid else None
    if key is None:
        logger.warning("JWT validation failed: not signed with a key of the Keycloak realm")
        return None

    try:
        claims = jwt.decode(
            token,
            key.key,
            # The algorithm the realm publishes this key for, never one the
            # token chose.
            algorithms=[key.algorithm_name],
            issuer=s["issuer"],
            leeway=_LEEWAY_S,
            # The audience is checked by the caller: Keycloak names its own
            # client in ``azp``, which PyJWT's audience check does not read.
            options={"verify_aud": False, "require": ["exp", "iss"]},
        )
    except jwt.ExpiredSignatureError:
        logger.warning("JWT expired")
        return None
    except jwt.InvalidIssuerError:
        logger.warning("JWT issuer mismatch")
        return None
    except jwt.PyJWTError as e:
        logger.warning("JWT validation failed: {}", e)
        return None

    if claims.get("typ") != "Bearer":
        logger.warning("JWT validation failed: not an access token (typ={!r})", claims.get("typ"))
        return None
    return claims


def _audiences(claims: dict) -> list[str]:
    aud = claims.get("aud")
    values = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
    return [a for a in values if isinstance(a, str)]


def _client_roles(claims: dict) -> dict[str, list[str]]:
    """``resource_access`` as client -> its roles, whatever shape arrived."""
    access = claims.get("resource_access")
    out: dict[str, list[str]] = {}
    for client, entry in (access.items() if isinstance(access, dict) else ()):
        roles = entry.get("roles") if isinstance(entry, dict) else None
        if isinstance(client, str) and isinstance(roles, list):
            out[client] = [r for r in roles if isinstance(r, str)]
    return out


def decode(token: str) -> dict | None:
    """Verify a Keycloak access token. Returns the payload in AuthCenter's
    shape (``sub``, ``scopes``, ``display_name``, ``org_code``) or None,
    with the person's ``affiliation`` beside it (``access_of``)."""
    s = settings()
    if not s["issuer"]:
        logger.error("SSO_PROVIDER=keycloak but KEYCLOAK_ISSUER_URL is not set: every sign-in is refused")
        return None

    claims = _verified_claims(token, s)
    if claims is None:
        return None
    if not _issued_for(claims, s["client_id"]):
        logger.warning("JWT audience mismatch")
        return None
    username = _text(claims.get(s["username_claim"]))
    if not username:
        logger.warning("JWT validation failed: no '{}' claim to name the account", s["username_claim"])
        return None

    scopes, affiliation = access_of(_client_roles(claims).get(s["client_id"], []))
    return {
        "sub": username,
        "scopes": scopes,
        "affiliation": affiliation,
        "display_name": _text(claims.get("name")),
        "org_code": _text(claims.get(s["org_claim"])),
    }


def decode_for(token: str, audience: str) -> dict | None:
    """Verify an access token issued for ``audience`` and say more of it
    than ``decode`` does, for the MCP gateway
    (``app/services/mcp_gateway.py``), whose audience is the gateway's own
    sign-in client. The signature, the keys, the issuer and the expiry are
    checked by the code ``decode`` uses, and "issued for" is ``decode``'s
    rule too (``_issued_for``: ``audience`` in the token's ``aud``, or as
    its ``azp``); what differs is what is read from it.

    Returns ``sub`` (the username), ``display_name``, ``org_code``,
    ``client`` (the ``azp``: the program that signed the person in),
    ``audiences``, ``roles`` (client -> the person's roles there, as the
    token carries them), ``scopes`` and ``affiliation`` (what their roles
    of ``audience`` give, ``access_of``: the same answer ``decode`` gives)
    and ``expires_at`` (epoch seconds), or None.
    """
    s = settings()
    if not s["issuer"] or not audience:
        return None
    claims = _verified_claims(token, s)
    if claims is None:
        return None
    audiences = _audiences(claims)
    if not _issued_for(claims, audience):
        logger.warning("JWT audience mismatch: not issued for '{}'", audience)
        return None
    username = _text(claims.get(s["username_claim"]))
    if not username:
        logger.warning("JWT validation failed: no '{}' claim to name the account", s["username_claim"])
        return None
    exp = claims.get("exp")
    roles = _client_roles(claims)
    scopes, affiliation = access_of(roles.get(audience, []))
    return {
        "sub": username,
        "display_name": _text(claims.get("name")),
        "org_code": _text(claims.get(s["org_claim"])),
        "client": _text(claims.get("azp")),
        "audiences": audiences,
        "roles": roles,
        "scopes": scopes,
        "affiliation": affiliation,
        "expires_at": int(exp) if isinstance(exp, (int, float)) else 0,
    }
