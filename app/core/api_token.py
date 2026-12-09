"""
API tokens: a short-lived Keycloak access token where an API key is taken.

An API key has no expiry. A program that can sign its user in at Keycloak
(a terminal tool, a desktop application) may send the access token it got
instead: the token names the person, the gateway finds their account, and
from there the request is that account's exactly as with its key (budget,
cloud cap, concurrency, bill). Keys keep working beside it; nothing about a
key changes.

Off unless ``API_TOKEN_ENABLED`` is on **and** sign-in is Keycloak
(``SSO_PROVIDER=keycloak``): the accounts are the ones the web sign-in
makes, under the same usernames.

Which token. One whose ``aud`` names the API's own audience
(``API_TOKEN_KEYCLOAK_CLIENT_ID``, ``gateway-api`` by default): a Keycloak
client that stands for the model API and signs nobody in. That is what
keeps it apart from the web sign-in's token, both ways:

- the web sign-in's token (``KEYCLOAK_CLIENT_ID``) is a browser's: the proxy
  in front turns the session cookie into it. Were it an API token, a page in
  that browser could spend the person's budget with nothing but the cookie;
- an API token opens the model API and the account endpoints, as the key
  does. It must not also pass as a web sign-in: that would trade it for the
  key itself at ``POST /auth/api-key``, and a short-lived credential would
  have bought a permanent one.

The MCP gateway's audience (``MCP_KEYCLOAK_CLIENT_ID``) is another matter,
and the site's choice. Left apart (the default), a token for one opens
nothing of the other. Set to the same client, one token a program obtained
opens both, and the realm needs nothing new for this: the clients and the
client scope made for the MCP gateway are the ones.

Who gets in is who gets into the web UI: the person holds the ``read`` (or
``admin``) role of the web sign-in's client, read from this token
(``resource_access``).

This module knows no request and no account: it says whether the feature is
served, whether a value claims to be an API token, whether it verifies, and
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
# ``scopes=["read"]``, which ``admin`` also satisfies): a role of the web
# sign-in's client, which the API token must carry too.
GATEWAY_ROLES = frozenset({"read", "admin"})

# Why a token that verified for the API audience is still not let in.
REFUSED_CLIENT = "client"            # signed in by a program API_TOKEN_ALLOWED_CLIENTS does not name
REFUSED_WEB_SIGN_IN = "web_sign_in"  # it would also pass the web sign-in's check
REFUSED_NO_READ = "no_read"          # the person lacks the gateway's read role


def settings() -> dict[str, Any]:
    """The API-token settings, read from the environment on each call."""
    kc = keycloak.settings()
    return {
        "enabled": os.getenv("API_TOKEN_ENABLED", "").strip().lower() in _TRUE,
        # The Keycloak client that stands for the API: the audience a token
        # must carry. Nobody signs in with it.
        "client_id": os.getenv("API_TOKEN_KEYCLOAK_CLIENT_ID", "").strip() or "gateway-api",
        # The programs (Keycloak clients, the token's ``azp``) that may bring
        # a person here. Empty: any client whose token has the audience.
        "allowed_clients": [
            c.strip() for c in os.getenv("API_TOKEN_ALLOWED_CLIENTS", "").split(",") if c.strip()
        ],
        "issuer": kc["issuer"],
        # The web sign-in's client (KEYCLOAK_CLIENT_ID): the gateway's own
        # roles are its roles, and a person needs ``read`` there as on the web UI.
        "sign_in_client": kc["client_id"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why no API token is accepted, or None when one is. Anything that is
    not clearly "on and able to work" is off: a bearer value is then an API
    key and nothing else, as before this existed."""
    s = s or settings()
    if not s["enabled"]:
        return "API_TOKEN_ENABLED is not on"
    if auth.sso_provider() != "keycloak":
        return "sign-in is not Keycloak (SSO_PROVIDER)"
    if not s["issuer"]:
        return "KEYCLOAK_ISSUER_URL is not set"
    if s["client_id"] == s["sign_in_client"]:
        # One client for both would make every web sign-in an API token: a
        # browser's session cookie would then be enough to call a model.
        return (
            "API_TOKEN_KEYCLOAK_CLIENT_ID is the web sign-in's client (KEYCLOAK_CLIENT_ID): "
            "it must be a client of its own"
        )
    return None


def is_enabled() -> bool:
    return unavailable_reason() is None


def log_status() -> None:
    """One line at startup: accepted or not, and why not when it was asked
    for. Called from the lifespan, so it never raises: a setting that cannot
    work leaves the API by key only, it does not stop the start."""
    try:
        s = settings()
        reason = unavailable_reason(s)
        if reason is None:
            logger.info(
                "API tokens: accepted | audience={} allowed_clients={}",
                s["client_id"], ",".join(s["allowed_clients"]) or "any",
            )
        elif s["enabled"]:
            logger.error("API tokens: API_TOKEN_ENABLED is on but none is accepted: {}", reason)
    except Exception as exc:
        logger.error("API tokens: the settings could not be read ({}); none is accepted", type(exc).__name__)


def addressed(value: str, s: dict[str, Any] | None = None) -> bool:
    """Whether ``value`` *says* it is an API token: a signed token's shape,
    with the API audience in its ``aud``. Read without verification, and
    never a reason to let anyone in: it only decides that the value is
    checked as a token (``verify``) and not counted as a wrong API key.
    Always False while the feature is off. Never raises."""
    try:
        s = s or settings()
        if unavailable_reason(s) is not None:
            return False
        parts = value.split(".")
        if len(parts) != 3 or not all(parts):
            return False
        claims = jwt.decode(value, options={"verify_signature": False})
        return s["client_id"] in keycloak._audiences(claims)
    except Exception:
        return False


def verify(token: str, s: dict[str, Any] | None = None) -> dict | None:
    """The payload of a token the realm signed for the API audience, or
    None: ``keycloak.decode_for``, the check the MCP gateway's audience gets
    (signature with the realm's keys, issuer, expiry, an access token, the
    audience in ``aud``). Blocking (the realm's keys may be read): never on
    the event loop. None while the feature is off."""
    s = s or settings()
    if unavailable_reason(s) is not None:
        return None
    return keycloak.decode_for(token, s["client_id"])


def sign_in_refusal(payload: dict, s: dict[str, Any] | None = None) -> str | None:
    """Why the person a verified token names is not let in, or None.
    ``payload`` is what ``verify`` returns.

    The token must not also be a web sign-in, by the web sign-in's own test
    (``keycloak._issued_for``: that client in ``aud``, or as the ``azp``):
    such a token would be traded for the account's API key at
    ``POST /auth/api-key``, and the browser's own token would call models.
    """
    s = s or settings()
    client = payload.get("client") or ""
    if s["allowed_clients"] and client not in s["allowed_clients"]:
        return REFUSED_CLIENT
    if s["sign_in_client"] in (payload.get("audiences") or ()) or client == s["sign_in_client"]:
        return REFUSED_WEB_SIGN_IN
    if not GATEWAY_ROLES & set((payload.get("roles") or {}).get(s["sign_in_client"], [])):
        return REFUSED_NO_READ
    return None
