"""
API tokens: a short-lived Keycloak access token where an API key is taken,
on the model API.

An API key has no expiry. A program that has its user's Keycloak access
token (it signed the person in, or it is a backend that holds one) may send
that token where the key goes: the token names the person, the gateway
finds their account, and from there the request is that account's exactly
as with its key (budget, cloud cap, IP allowlist, concurrency, bill). Keys
keep working beside it; nothing about a key changes.

Which token. The gateway's own: an access token of the client people sign
in to the gateway with (``KEYCLOAK_CLIENT_ID``), the one the web UI, the
account endpoints and ``POST /auth/api-key`` already take. There is no
client and no audience of its own for this (the owner's decision, 2026-12:
one client for the gateway). It is checked by ``auth._decode_jwt``, the one
SSO token check, and by nothing else.

Off unless ``API_KEYCLOAK_TOKEN_ENABLED`` is on **and** sign-in is Keycloak
(``SSO_PROVIDER=keycloak``). Off is exactly what was there before: the
model API takes an API key and the sign-in's token is a wrong key there.

What switching it on means, since the token is the web sign-in's:

- that token could already be traded for the account's permanent key at
  ``POST /auth/api-key``, so it opens nothing its holder could not reach;
- a browser's session is such a token once the proxy has traded the cookie
  for it. A request by token is therefore refused when another site's page
  sent it (``deps._api_token_account``, the check the account endpoints'
  sign-in runs); a key never is.

Who gets in is who gets into the web UI: the ``read`` (or ``admin``) role of
that client, which the token carries as its scopes.

This module knows no request and no account: it says whether the feature is
served, whether a value claims to be such a token, whether it verifies, and
whether the person it names is let in. Finding the account and applying the
key's rules (the IP allowlist, the daily limit) is ``deps._authenticate``.
A token is never logged and never part of an answer.
"""

from __future__ import annotations

import os
from typing import Any

import jwt

from app.core import auth, keycloak
from app.core.logger import logger

_TRUE = frozenset({"1", "true", "on", "yes"})

# Who may use the gateway at all, as on the web UI (``get_web_user`` with
# ``scopes=["read"]``, which ``admin`` also satisfies).
GATEWAY_ROLES = frozenset({"read", "admin"})

# The one setting.
_SWITCH = "API_KEYCLOAK_TOKEN_ENABLED"

# Why a token that verified is still not let in.
REFUSED_NO_READ = "no_read"          # the person lacks the gateway's read role


def settings() -> dict[str, Any]:
    """The API-token settings, read from the environment on each call."""
    kc = keycloak.settings()
    return {
        "enabled": os.getenv(_SWITCH, "").strip().lower() in _TRUE,
        "issuer": kc["issuer"],
        # The client people sign in to the gateway with (KEYCLOAK_CLIENT_ID):
        # the token is one of its own, or one that names it in ``aud``.
        "client_id": kc["client_id"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why no API token is accepted, or None when one is. Anything that is
    not clearly "on and able to work" is off: a bearer value is then an API
    key and nothing else, as before this existed."""
    s = s or settings()
    if not s["enabled"]:
        return "API_KEYCLOAK_TOKEN_ENABLED is not on"
    if auth.sso_provider() != "keycloak":
        return "sign-in is not Keycloak (SSO_PROVIDER)"
    if not s["issuer"]:
        return "KEYCLOAK_ISSUER_URL is not set"
    return None


def is_enabled() -> bool:
    return unavailable_reason() is None


def unread_settings() -> list[str]:
    """The names in the environment that look like a setting of this feature
    and are not read. It has one switch; while it was built it had others
    (``API_TOKEN_ENABLED``, ``API_TOKEN_KEYCLOAK_CLIENT_ID``,
    ``API_TOKEN_ALLOWED_CLIENTS``), and a ``.env`` written then would say
    "on", or "only these clients", to a gateway that reads neither."""
    return sorted(
        name for name, value in os.environ.items()
        if name.startswith(("API_TOKEN_", "API_KEYCLOAK_TOKEN_")) and name != _SWITCH and value.strip()
    )


def log_status() -> None:
    """One line at startup: accepted or not, and why not when it was asked
    for. Called from the lifespan, so it never raises: a setting that cannot
    work leaves the API by key only, it does not stop the start."""
    try:
        unread = unread_settings()
        if unread:
            logger.warning(
                "API tokens: {} set but not read. The one setting is {}: it takes any access token issued "
                "for the gateway's own client, and which clients may bring one is not a setting.",
                ", ".join(unread), _SWITCH,
            )
        s = settings()
        reason = unavailable_reason(s)
        if reason is None:
            logger.info("API tokens: accepted on the model API | client={}", s["client_id"])
        elif s["enabled"]:
            logger.error("API tokens: API_KEYCLOAK_TOKEN_ENABLED is on but none is accepted: {}", reason)
    except Exception as exc:
        logger.error("API tokens: the settings could not be read ({}); none is accepted", type(exc).__name__)


def addressed(value: str, s: dict[str, Any] | None = None) -> bool:
    """Whether ``value`` *says* it is a token of the gateway's client: a
    signed token's shape, with that client as its ``azp`` or in its ``aud``.
    Read without verification, and never a reason to let anyone in: it only
    decides that the value is checked as a token (``verify``) and not
    counted as a wrong API key. Always False while the feature is off.
    Never raises."""
    try:
        s = s or settings()
        if unavailable_reason(s) is not None:
            return False
        parts = value.split(".")
        if len(parts) != 3 or not all(parts):
            return False
        claims = jwt.decode(value, options={"verify_signature": False})
        return keycloak._issued_for(claims, s["client_id"])
    except Exception:
        return False


def verify(token: str, s: dict[str, Any] | None = None) -> dict | None:
    """The payload of a token the web sign-in's check accepts (``sub``,
    ``scopes``, ``display_name``, ``org_code``), or None:
    ``auth._decode_jwt``, the one SSO token check (signature with the
    realm's keys, issuer, expiry, an access token, issued for the gateway's
    client). Blocking (the realm's keys may be read): never on the event
    loop. None while the feature is off."""
    s = s or settings()
    if unavailable_reason(s) is not None:
        return None
    payload = auth._decode_jwt(token)  # module attribute: tests patch it
    return payload if payload and payload.get("sub") else None


def sign_in_refusal(payload: dict) -> str | None:
    """Why the person a verified token names is not let in, or None.
    ``payload`` is what ``verify`` returns."""
    if not GATEWAY_ROLES & set(payload.get("scopes") or ()):
        return REFUSED_NO_READ
    return None
