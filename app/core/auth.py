"""
JWT authentication helper for web UI routes.

With oauth2-proxy in front of nginx, the flow is:
  Browser → nginx → auth_request to oauth2-proxy → inject Authorization header → Gateway

This module decodes the JWT from the Authorization header (injected by nginx)
and returns the authenticated user.

The JWT is a Keycloak access token of the gateway's sign-in client
(``app/core/keycloak.py``); Keycloak is the only SSO provider (AuthCenter's
token check was taken out, the owner's decision, 2026-12). ``_decode_jwt``
is the one token check: a token comes out of it as the gateway's own payload
(``sub``, ``scopes``, ``display_name``, ``org_code``), and nothing after it
reads a Keycloak claim.
"""

from __future__ import annotations

import os

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, SecurityScopes
from sqlmodel import Session, select

from app.core import keycloak
from app.core.config import get_default_daily_limit
from app.core.database import get_session
from app.core.logger import logger
from app.models.schema import User


class AccountDisabledError(Exception):
    """Raised when an authenticated user has is_disabled=True.

    Caught by a global exception handler that renders an HTML page for
    browser requests and returns JSON 403 for API clients.
    """
    def __init__(self, username: str = ""):
        self.username = username
        super().__init__(f"Account '{username}' is disabled.")

_bearer = HTTPBearer(auto_error=False)

# ``SSO_PROVIDER`` chose between AuthCenter and Keycloak until AuthCenter's
# check was taken out. It is no longer read as a switch; a ``.env`` that still
# names another provider is a site that has not moved, and is refused.
_PROVIDER = "keycloak"
# The settings only AuthCenter's check read: said at startup when still set.
RETIRED_SETTINGS = ("AUTH_CENTER_APP_ID", "AUTH_CENTER_PUBLIC_KEY_PATH", "AUTH_BASE_URL")


def retired_provider() -> str:
    """What a leftover ``SSO_PROVIDER`` names when it is not Keycloak, else
    empty (unset, empty and ``keycloak`` are all fine)."""
    named = os.getenv("SSO_PROVIDER", "").strip().lower()
    return "" if named in ("", _PROVIDER) else named


def check_sso_settings() -> None:
    """Refuse to start on an SSO setting that cannot work, instead of
    starting and answering 401 to every sign-in. Called from the lifespan."""
    named = retired_provider()
    if named:
        raise RuntimeError(
            f"SSO_PROVIDER={named!r}: sign-in is Keycloak's and nothing else (AuthCenter's was taken out). "
            "Set up the realm (KEYCLOAK_ISSUER_URL, docs/keycloak-setup.md), then delete SSO_PROVIDER from .env."
        )
    missing = keycloak.missing_settings()
    if missing:
        raise RuntimeError(f"Sign-in (Keycloak) needs {', '.join(missing)} in .env.")
    s = keycloak.settings()
    logger.info("Sign-in: Keycloak | issuer={} client={}", s["issuer"], s["client_id"])
    roles = keycloak.role_settings()
    # Which roles of the client let whom in, as they are read: a list
    # that is not what was meant shows here, not at the first refusal.
    logger.info(
        "Keycloak roles of '{}': admin={} | users (parent company)={} | users (subsidiary)={}",
        s["client_id"], ",".join(roles["admin"]) or "-", ",".join(roles["user"]) or "-",
        ",".join(roles["subsidiary"]) or "-",
    )
    for problem in roles["problems"]:
        logger.error("Keycloak role lists: {}", problem)
    unread = [name for name in RETIRED_SETTINGS if os.getenv(name, "").strip()]
    if unread:
        logger.warning("No longer read (AuthCenter's settings; delete them from .env): {}", ", ".join(unread))


def _decode_jwt(token: str) -> dict | None:
    """Decode and verify an access token of the gateway's sign-in client.
    Returns the payload (``sub``, ``scopes``, ``display_name``, ``org_code``,
    ``affiliation``) or None.

    The one token check there is: the web UI, ``POST /auth/api-key``, an API
    token and the audit log's actor all go through it, and it is
    ``keycloak.decode``.
    """
    named = retired_provider()
    if named:
        # The lifespan refuses to start like this; a token must never be
        # checked for a site whose setting says it signs in somewhere else.
        logger.error("SSO_PROVIDER={!r} is not Keycloak: sign-in refused", named)
        return None
    return keycloak.decode(token)


def _sync_user(
    session: Session, username: str, display_name: str, org_code: str, *,
    affiliation: str = "", source: str = "JWT",
) -> User:
    """Find or auto-provision a user, syncing IdP fields.

    ``affiliation`` is what the provider said of the person (``parent`` /
    ``subsidiary``, ``keycloak.access_of``); like the other fields, an empty
    one never overwrites what is known. ``source`` only says in the log how
    a new account came to be.
    """
    if affiliation not in keycloak.AFFILIATIONS:
        affiliation = ""
    user = session.exec(select(User).where(User.username == username)).first()
    if user is None:
        user = User(
            username=username,
            display_name=display_name,
            org_code=org_code,
            affiliation=affiliation,
            daily_limit_usd=get_default_daily_limit(),
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        logger.info("Auto-provisioned user '{}' via {}", username, source)
    else:
        if user.is_service_account:
            # A service account is a program's: API key only. Its name is no
            # longer set apart by a prefix, so a person whose Keycloak
            # username equals it must not be signed in as it (and, through
            # POST /auth/api-key, be handed its key).
            logger.warning("SSO sign-in refused: '{}' is a service account", username)
            raise HTTPException(
                status_code=403,
                detail=f"'{username}' is a service account and has no sign-in. Ask an administrator.",
            )
        changed = False
        if display_name and user.display_name != display_name:
            user.display_name = display_name
            changed = True
        if org_code and user.org_code != org_code:
            user.org_code = org_code
            changed = True
        if affiliation and user.affiliation != affiliation:
            user.affiliation = affiliation
            changed = True
        if changed:
            session.add(user)
            session.commit()
            session.refresh(user)
    session.expunge(user)
    return user


def get_web_user(
    security_scopes: SecurityScopes,
    request: Request,
    session: Session = Depends(get_session),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    """FastAPI Security dependency: validate JWT and enforce declared scopes.

    Usage in routes:
        user: User = Security(get_web_user, scopes=["read"])   # read or admin
        user: User = Security(get_web_user, scopes=["admin"])  # admin only
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="Missing access token.")

    payload = _decode_jwt(credentials.credentials)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid access token.")

    username: str = payload.get("sub", "")
    token_scopes: list[str] = payload.get("scopes", [])
    display_name: str = payload.get("display_name", "")
    org_code: str = payload.get("org_id", "") or payload.get("org_code", "")

    # Check required scopes — "admin" satisfies any scope requirement
    if security_scopes.scopes:
        if "admin" not in token_scopes:
            for scope in security_scopes.scopes:
                if scope not in token_scopes:
                    raise HTTPException(
                        status_code=403,
                        detail=f"Insufficient scope: '{scope}' required.",
                    )

    user = _sync_user(session, username, display_name, org_code, affiliation=str(payload.get("affiliation") or ""))
    user.is_admin = "admin" in token_scopes
    if user.is_disabled and not user.is_admin:
        # Admins keep web-UI access even when their own row is flagged
        # disabled, so they can never accidentally lock themselves out.
        logger.warning("Web auth rejected: user '{}' is disabled", user.username)
        raise AccountDisabledError(user.username)
    return user
