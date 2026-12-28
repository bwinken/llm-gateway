"""
MCP gateway (beta): one MCP endpoint in front of the MCP servers of other
applications. Set-up, flows, design and phases: ``docs/mcp-gateway/``.

What is here: who the caller is, the MCP messages, the tools a client is
listed, and which data sources a caller may use. The servers behind it are
the admin's registry (``mcp_servers``); what is sent to one, and kept of its
answers, is ``mcp_downstream``.

- who the caller is: a Keycloak access token issued for the gateway's own
  client, the one people sign in to the gateway with
  (``keycloak.decode_for``), never an API key, of a person who holds that
  client's ``read`` role, as on the web UI;
- the MCP messages a client needs to connect and list tools (``initialize``,
  ``ping``, ``tools/list``, ``tools/call``), stateless: no session, one
  answer per POST;
- the tools a client is listed, which are the gateway's own and the same few
  however many data sources are behind it (meta-tools):
  ``gateway__search_tools`` finds a tool among the sources the caller may
  use, ``gateway__list_sources`` names those sources, ``gateway__call_tool``
  calls a tool that was found. A source's tools are never listed themselves;
- the gateway's own source, two diagnostic tools, so the whole path
  (sign-in, find, call) can be seen from a client before any application is
  connected: ``gateway__whoami`` (what the gateway read from the token) and
  ``gateway__exchange_check`` (whether Keycloak exchanges the caller's token
  for one a named application accepts: RFC 8693, the call the gateway makes
  before it forwards a tool call);
- the registered servers the caller holds a Keycloak client role in, which
  Keycloak is asked (``held_roles``: the caller's own token need not carry
  the applications' roles): their tools are found and called like the gateway's own, named
  ``<server>__<tool>``, and a call is forwarded with a token Keycloak
  exchanged for that application, never with the caller's own.

Off unless ``MCP_GATEWAY_ENABLED`` is on and the realm is set
(``KEYCLOAK_ISSUER_URL``): the accounts are the ones the web UI's sign-in
makes, under the same usernames.

This module knows no request and no router: it takes a ``Caller`` and a
parsed message and returns the answer. A token is never logged and never
part of an answer; nothing here is billed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx
import jwt

from app.core import keycloak
from app.core.api_versions import GATEWAY_VERSION
from app.core.logger import logger
from app.core.util import first_text
from app.services import mcp_downstream, mcp_servers

# The MCP revisions this endpoint answers, newest first. A client that asks
# for another one is offered the newest, as the specification says.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
# The MCP methods answered, and no other: tools only (no resources, prompts
# or sampling). ``handle`` refuses a method that is not here.
METHODS = ("initialize", "ping", "tools/list", "tools/call")
SERVER_NAME = "llm-gateway"

# A tool is named <server>__<tool>. ``gateway`` is the gateway's own.
SEPARATOR = "__"
OWN_SERVER = "gateway"

_TOKEN_TIMEOUT_S = 10.0
# The calls to Keycloak's token endpoint block, and have threads of their
# own: with Keycloak slow or down they queue here, and never take the
# threads the rest of the gateway writes its usage rows and runs its jobs on
# (asyncio's default executor) or authenticates on (FastAPI's threadpool).
_EXCHANGE_THREADS = 4
_exchange_pool = ThreadPoolExecutor(max_workers=_EXCHANGE_THREADS, thread_name_prefix="mcp-exchange")
# How long one caller waits for an exchange, queueing included, and how many
# may be queued or running at once: with Keycloak not answering, the ones
# after that are told so at once instead of waiting behind the others.
_EXCHANGE_WAIT_S = 15.0
_EXCHANGE_PENDING_MAX = 32
_DETAIL_MAX = 300
# How long a worker goes by what Keycloak said of a person's roles in the
# applications: a role taken away closes the application after this long, and
# one given opens it. Only an answer is kept, never a failure.
ROLES_TTL_S = 60.0
_ROLES_CACHE_MAX = 2000

# Searching. A result carries a tool's whole description and schema, so few
# are returned: a model that needs more searches again with better words.
SEARCH_DEFAULT = 5
SEARCH_MAX = 10
_QUERY_MAX = 200
_TRUE = frozenset({"1", "true", "on", "yes"})
_FALSE = frozenset({"0", "false", "off", "no"})

# JSON-RPC 2.0 error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


# The exchange secret's name while MCP had a Keycloak client of its own.
RETIRED_SECRET = "MCP_KEYCLOAK_CLIENT_SECRET"


# What a person's MCP client calls this gateway, in the command the dashboard
# gives them. It is pasted into a terminal and becomes part of every tool's
# name there (``mcp__<name>__gateway__search_tools``, 64 characters at most).
DEFAULT_CLIENT_NAME = "company"
_CLIENT_NAME = re.compile(r"(?!.*__)[A-Za-z0-9][A-Za-z0-9_-]{0,31}")


def client_name(raw: str) -> str:
    """``MCP_CLIENT_NAME`` as given, or the default for one a client would
    not take (the preflight says so)."""
    return raw if _CLIENT_NAME.fullmatch(raw) else DEFAULT_CLIENT_NAME


def settings() -> dict[str, Any]:
    """The MCP gateway's settings, read from the environment on each call."""
    kc = keycloak.settings()
    jwks_url = kc["jwks_url"]
    # Beside the key set, so an internal address for Keycloak
    # (KEYCLOAK_JWKS_URL) is the one the exchange uses too.
    token_url = os.getenv("MCP_KEYCLOAK_TOKEN_URL", "").strip() or (
        jwks_url[: -len("certs")] + "token" if jwks_url.endswith("/certs")
        else f"{kc['issuer']}/protocol/openid-connect/token" if kc["issuer"] else ""
    )
    return {
        "enabled": os.getenv("MCP_GATEWAY_ENABLED", "").strip().lower() in _TRUE,
        # The gateway's own Keycloak client (KEYCLOAK_CLIENT_ID), the one
        # people sign in to the gateway with: a caller's token must be
        # issued for it, a caller needs its ``read`` role as on the web UI,
        # and it is who the gateway is when it asks Keycloak to exchange a
        # token. No client of its own for MCP (the owner's decision).
        "client_id": kc["client_id"],
        # That client's secret, for the exchange: KEYCLOAK_CLIENT_SECRET,
        # named like KEYCLOAK_CLIENT_ID because it is that client's. Its name
        # in the two-client design (MCP_KEYCLOAK_CLIENT_SECRET) is not read:
        # what a site has there is the retired client's secret.
        "client_secret": os.getenv("KEYCLOAK_CLIENT_SECRET", "").strip(),
        # The programs (Keycloak clients, the token's ``azp``) that may bring
        # a person here. Empty: any client whose token is issued for the
        # gateway's client.
        "allowed_clients": [
            c.strip() for c in os.getenv("MCP_ALLOWED_CLIENTS", "").split(",") if c.strip()
        ],
        # https://<gateway>/mcp as clients reach it. Empty: taken from the request.
        "public_url": os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/"),
        # The name the dashboard's command gives this gateway in a person's client.
        "client_name": client_name(os.getenv("MCP_CLIENT_NAME", "").strip()),
        "scopes": os.getenv("MCP_SCOPES", "").split(),
        "diagnostics": os.getenv("MCP_DIAGNOSTIC_TOOLS", "").strip().lower() not in _FALSE,
        "issuer": kc["issuer"],
        "token_url": token_url,
        "ca_file": kc["ca_file"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why the endpoint is not served, or None when it is. Anything that is
    not clearly "on and able to work" is off."""
    s = s or settings()
    if not s["enabled"]:
        return "MCP_GATEWAY_ENABLED is not on"
    if not s["issuer"]:
        return "KEYCLOAK_ISSUER_URL is not set"
    return None


def is_enabled() -> bool:
    return unavailable_reason() is None


def log_status() -> None:
    """One line at startup: served or not, and why not when it was asked for.
    Called from the lifespan, so it never raises: a beta that is off by
    default must not be able to stop the gateway from starting."""
    try:
        _log_status()
    except Exception as exc:
        logger.error("MCP gateway (beta): its settings could not be read ({}); it is not served", type(exc).__name__)


def _log_status() -> None:
    s = settings()
    reason = unavailable_reason(s)
    if reason is None:
        logger.info(
            "MCP gateway (beta): on | client={} allowed_clients={} exchange={}",
            s["client_id"], ",".join(s["allowed_clients"]) or "any",
            "configured" if s["client_secret"] else "no client secret",
        )
        unread = unread_settings(s)
        if "MCP_KEYCLOAK_CLIENT_ID" in unread:
            # A site set up for the two-client design: its tokens name the
            # old audience and are a 401 until the realm is changed.
            logger.warning(
                "MCP gateway (beta): MCP_KEYCLOAK_CLIENT_ID ({}) is no longer read. A caller's token must be "
                "issued for the gateway's own client ({}), and KEYCLOAK_CLIENT_SECRET must be that "
                "client's secret (docs/mcp-gateway/keycloak.md).",
                os.getenv("MCP_KEYCLOAK_CLIENT_ID", "").strip(), s["client_id"],
            )
        if RETIRED_SECRET in unread:
            # Never its value: only that the name is set.
            logger.warning(
                "MCP gateway (beta): {} is set but no longer read. The secret of the gateway's client ({}) "
                "is KEYCLOAK_CLIENT_SECRET, which is {}.",
                RETIRED_SECRET, s["client_id"],
                "set" if s["client_secret"] else "not set: no token can be exchanged",
            )
    elif s["enabled"]:
        logger.error("MCP gateway (beta): MCP_GATEWAY_ENABLED is on but it is not served: {}", reason)


def unread_settings(s: dict[str, Any] | None = None) -> list[str]:
    """The settings of the two-client design that are still set and no
    longer read (see ``_log_status``): names only, never a value. What the
    admin page says beside the startup log's warnings."""
    s = s or settings()
    names: list[str] = []
    retired = os.getenv("MCP_KEYCLOAK_CLIENT_ID", "").strip()
    if retired and retired != s["client_id"]:
        names.append("MCP_KEYCLOAK_CLIENT_ID")
    if os.getenv(RETIRED_SECRET, "").strip():
        names.append(RETIRED_SECRET)
    return names


# ---------------------------------------------------------------------------
# Where a client signs in (RFC 9728 protected resource metadata)
# ---------------------------------------------------------------------------

def resource_url(base_url: str, s: dict[str, Any] | None = None) -> str:
    """The endpoint's own address: the setting, else the request's origin."""
    s = s or settings()
    return s["public_url"] or f"{base_url.rstrip('/')}/mcp"


def metadata_url(base_url: str, s: dict[str, Any] | None = None) -> str:
    """Where the metadata is served: the well-known name goes between the
    host and the resource's path (RFC 9728 section 3.1)."""
    parts = urlsplit(resource_url(base_url, s))
    return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"


def resource_metadata(base_url: str) -> dict[str, Any]:
    s = settings()
    out: dict[str, Any] = {
        "resource": resource_url(base_url, s),
        "authorization_servers": [s["issuer"]],
        "bearer_methods_supported": ["header"],
        "resource_name": "LLM Gateway MCP",
    }
    if s["scopes"]:
        out["scopes_supported"] = list(s["scopes"])
    return out


# ---------------------------------------------------------------------------
# The caller
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Caller:
    """The person a verified token names, and what the token says of them."""

    username: str
    client: str  # the token's azp: the program that signed the person in
    audiences: tuple[str, ...]
    # Keycloak client -> the person's roles there, as this token carries them:
    # the gateway's own client, which says whether they may come in at all.
    roles: dict[str, list[str]]
    expires_at: int
    # Kept for the exchange only. Never logged, never returned.
    token: str = field(repr=False, compare=False)
    # The same for the applications, as Keycloak says (``with_applications``).
    # None: not asked, or no answer. Never "no role".
    applications: dict[str, list[str]] | None = None


def caller_from(payload: dict, token: str) -> Caller:
    return Caller(
        username=payload["sub"],
        client=payload.get("client") or "",
        audiences=tuple(payload.get("audiences") or ()),
        roles=dict(payload.get("roles") or {}),
        expires_at=int(payload.get("expires_at") or 0),
        token=token,
    )


# Who may use the gateway at all, as on the web UI (``get_web_user`` with
# ``scopes=["read"]``, which ``admin`` also satisfies): a role of the
# gateway's client.
GATEWAY_ROLES = frozenset({"read", "admin"})

# Why a token that verified is still not let in.
REFUSED_CLIENT = "client"            # signed in by a program MCP_ALLOWED_CLIENTS does not name
REFUSED_NO_READ = "no_read"          # the person lacks the gateway's read role


def sign_in_refusal(payload: dict, s: dict[str, Any] | None = None) -> str | None:
    """Why the person a verified token names is not let in, or None.
    ``payload`` is what ``keycloak.decode_for`` returns. The endpoint's auth
    and the preflight both ask here, so they cannot disagree.

    Who gets in is who gets into the gateway's web UI: the person holds the
    ``read`` (or ``admin``) role of the gateway's client, read from this
    token.
    """
    s = s or settings()
    if s["allowed_clients"] and (payload.get("client") or "") not in s["allowed_clients"]:
        return REFUSED_CLIENT
    # Which of the client's roles let a person in is the site's to name
    # (``keycloak.access_of``): the same reading the web sign-in makes.
    scopes, _ = keycloak.access_of((payload.get("roles") or {}).get(s["client_id"], []))
    if not GATEWAY_ROLES & set(scopes):
        return REFUSED_NO_READ
    return None


# ---------------------------------------------------------------------------
# Token exchange (RFC 8693)
# ---------------------------------------------------------------------------

def _post_token(url: str, data: dict[str, str], ca_file: str) -> httpx.Response:
    """POST to Keycloak's token endpoint. Blocking: call it from a thread."""
    verify: Any = ssl.create_default_context(cafile=ca_file) if ca_file else True
    return httpx.post(url, data=data, timeout=_TOKEN_TIMEOUT_S, verify=verify)


def _short(value: Any) -> str:
    return value.strip()[:_DETAIL_MAX] if isinstance(value, str) else ""


_exchange_pending = 0
BUSY = "busy"
TIMED_OUT = "timeout"


def _exchange_done(_future: Any) -> None:
    global _exchange_pending
    _exchange_pending = max(0, _exchange_pending - 1)


async def exchange_async(subject_token: str, audience: str) -> dict[str, Any]:
    """``exchange`` from the event loop, on the exchange's own threads.
    Bounded: at most ``_EXCHANGE_PENDING_MAX`` queued or running (one more
    is ``busy`` at once), and a caller waits ``_EXCHANGE_WAIT_S`` at most
    (``timeout``; the call to Keycloak ends by its own timeout). Never
    raises."""
    global _exchange_pending
    if _exchange_pending >= _EXCHANGE_PENDING_MAX:
        return {"ok": False, "error": BUSY,
                "error_description": "Too many token exchanges are waiting for Keycloak."}
    _exchange_pending += 1
    future = asyncio.get_running_loop().run_in_executor(_exchange_pool, exchange, subject_token, audience)
    # When the call itself ends, not when its caller stops waiting for it.
    future.add_done_callback(_exchange_done)
    try:
        return await asyncio.wait_for(asyncio.shield(future), _EXCHANGE_WAIT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": TIMED_OUT, "error_description": "Keycloak did not answer in time."}


# For the admin page (``exchange_status``): how this worker's last exchange
# went, as (time.monotonic(), "" when Keycloak gave a token, else the error).
_last_exchange: tuple[float, str] | None = None
# Keycloak refusing the gateway itself, whatever was asked for: the client
# or its secret is wrong. Any other refusal is about that one exchange (the
# person has no role in the application, the audience is not a client).
_OWN_REFUSALS = frozenset({"invalid_client", "unauthorized_client"})
UNREACHABLE = "unreachable"


def exchange(subject_token: str, audience: str) -> dict[str, Any]:
    """Ask Keycloak for a token ``audience`` accepts, for the person
    ``subject_token`` names. Blocking (async callers use ``exchange_async``).
    Never raises. ``ALL_APPLICATIONS`` as the audience is for reading the
    person's roles only (``held_roles``).

    ``{"ok": True, "access_token", "expires_in"}`` or
    ``{"ok": False, "error", "error_description"}``: Keycloak's own two
    fields when it refused, the kind of failure when it was not reached. The
    client secret and the response body are never part of either.
    """
    global _last_exchange
    result = _exchange(subject_token, audience)
    try:
        if result.get("error") != "not_configured":  # Keycloak was not asked
            _last_exchange = (time.monotonic(), "" if result.get("ok") else str(result.get("error") or "")[:80])
    except Exception:
        pass
    return result


def exchange_status() -> dict[str, Any]:
    """How this worker's last token exchange went, for the admin page
    (*Keycloak connections*). It asks Keycloak nothing and never raises;
    each worker remembers its own, and none has anything to say until a
    client has had a token exchanged.

    ``s_ago``: seconds since the last exchange (None: none yet). ``error``:
    "" when Keycloak gave a token, ``unreachable`` when it was not reached,
    else Keycloak's own error code. ``own``: the refusal was of the gateway
    itself (its client or secret), not of what was asked for.
    """
    last = _last_exchange
    if last is None:
        return {"s_ago": None, "error": "", "own": False}
    return {"s_ago": max(0.0, time.monotonic() - last[0]), "error": last[1],
            # ``http_<status>``: an answer with no error of Keycloak's own in
            # it (a proxy's 502), so not about what was asked for either.
            "own": last[1] in _OWN_REFUSALS or last[1] == UNREACHABLE or last[1].startswith("http_")}


def _exchange(subject_token: str, audience: str) -> dict[str, Any]:
    s = settings()
    if not s["client_secret"]:
        return {"ok": False, "error": "not_configured",
                "error_description": "KEYCLOAK_CLIENT_SECRET is not set: the gateway cannot ask Keycloak."}
    if not s["token_url"]:
        return {"ok": False, "error": "not_configured", "error_description": "Keycloak's token endpoint is not known."}
    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": s["client_id"],
        "client_secret": s["client_secret"],
        "subject_token": subject_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
    }
    if audience:
        data["audience"] = audience
    try:
        resp = _post_token(s["token_url"], data, s["ca_file"])
    except Exception as exc:
        logger.error("MCP token exchange failed | audience={} error={}", audience or "(all)", type(exc).__name__)
        return {"ok": False, "error": UNREACHABLE,
                "error_description": f"Keycloak could not be reached ({type(exc).__name__})."}
    try:
        body = resp.json()
    except Exception:
        body = None
    body = body if isinstance(body, dict) else {}
    if resp.status_code == 200 and isinstance(body.get("access_token"), str):
        expires_in = body.get("expires_in")
        return {"ok": True, "access_token": body["access_token"],
                "expires_in": int(expires_in) if isinstance(expires_in, (int, float)) else 0}
    error = _short(body.get("error")) or f"http_{resp.status_code}"
    logger.warning("MCP token exchange refused | audience={} status={} error={}", audience or "(all)", resp.status_code, error)
    return {"ok": False, "status": resp.status_code, "error": error,
            "error_description": _short(body.get("error_description"))}


def exchange_hint(error: str, description: str) -> str:
    """What to look at in Keycloak for an exchange it refused, from its own
    two fields ("" when they point at nothing in particular). One reading
    for the admin page's test and for the preflight."""
    text = f"{error} {description}".lower()
    if "audience" in text:
        return ("The person holds no role in that application, or the gateway's client cannot see its roles: "
                "the gateway's client needs Full scope allowed On and the built-in 'roles' scope as a default")
    if "not enabled" in text or "not allowed" in text or "not supported" in text or "unsupported" in text:
        return "Clients → the gateway's client → Capability config → Standard Token Exchange: On (Keycloak 26.2+)"
    if "session" in text or "not active" in text or "expired" in text or "invalid token" in text:
        return "The token is expired or its session ended: take a fresh one (they live minutes)"
    if error in _OWN_REFUSALS:
        return "Keycloak refused the gateway's own client: KEYCLOAK_CLIENT_ID and KEYCLOAK_CLIENT_SECRET"
    return ""


# ---------------------------------------------------------------------------
# The person's roles in the applications, as Keycloak says
# ---------------------------------------------------------------------------

# The audience of the one exchange that asks for every application at once.
# Keycloak then answers with a token that carries the person's roles in every
# client the gateway's client can see, and that all of those applications
# would accept: it is read here and dropped, never kept and never sent on.
ALL_APPLICATIONS = ""


@dataclass(frozen=True)
class Held:
    """The person's roles (Keycloak client -> roles), or why they are not
    known: ``roles`` is None then, which is never "no role"."""

    roles: dict[str, list[str]] | None
    error: str = ""
    error_description: str = ""


def _held(result: dict[str, Any]) -> Held:
    if not result.get("ok"):
        return Held(None, str(result.get("error") or "")[:80], _short(result.get("error_description")))
    try:
        # Straight from Keycloak over TLS, for the gateway to read.
        claims = jwt.decode(result["access_token"], options={"verify_signature": False})
    except jwt.PyJWTError:
        return Held(None, "not_a_token", "What Keycloak returned could not be read.")
    return Held(keycloak._client_roles(claims))


def held_roles(subject_token: str) -> Held:
    """Ask Keycloak for the roles the person holds now, in every application
    at once. Blocking (the preflight's); never raises. What it says does not
    depend on what ``subject_token`` carries, but on what the gateway's own
    client can see (Full scope allowed, and the built-in ``roles`` scope)."""
    return _held(exchange(subject_token, ALL_APPLICATIONS))


async def held_roles_async(subject_token: str) -> Held:
    """``held_roles`` from the event loop, bounded as any exchange is."""
    return _held(await exchange_async(subject_token, ALL_APPLICATIONS))


# Clients every realm has of its own, with roles everybody is given.
_KEYCLOAKS_OWN = frozenset({"account", "broker", "realm-management"})


def application_roles(roles: dict[str, list[str]], client_id: str) -> dict[str, list[str]]:
    """Of the roles Keycloak said, those a reader means by "in the
    applications": not the gateway's own, nor those of Keycloak's built-in
    clients. For showing only; ``may_use`` reads the entry's client."""
    return {c: r for c, r in roles.items() if r and c != client_id and c not in _KEYCLOAKS_OWN}


# username -> (the roles, time.monotonic() until which they are gone by).
_roles_kept: dict[str, tuple[dict[str, list[str]], float]] = {}


def reset() -> None:
    """Forget what this worker knows of people's roles (tests)."""
    _roles_kept.clear()


async def with_applications(caller: Caller) -> Caller:
    """The caller with their roles in the applications: what this worker
    was told in the last ``ROLES_TTL_S``, else what Keycloak says now. With
    no server switched on nothing is asked. ``applications`` stays None when
    Keycloak gave no answer: the caller is offered no server then, and is
    told that it could not be checked."""
    if caller.applications is not None:
        return caller
    if not mcp_servers.enabled():
        return replace(caller, applications={})
    now = time.monotonic()
    kept = _roles_kept.get(caller.username)
    if kept is not None and kept[1] > now:
        return replace(caller, applications=kept[0])
    _roles_kept.pop(caller.username, None)
    held = await held_roles_async(caller.token)
    if held.roles is None:
        return caller
    if len(_roles_kept) >= _ROLES_CACHE_MAX:
        for stale in [name for name, (_r, until) in _roles_kept.items() if until <= now]:
            del _roles_kept[stale]
        while len(_roles_kept) >= _ROLES_CACHE_MAX:
            del _roles_kept[next(iter(_roles_kept))]   # the oldest kept
    _roles_kept[caller.username] = (held.roles, time.monotonic() + ROLES_TTL_S)
    return replace(caller, applications=held.roles)


# ---------------------------------------------------------------------------
# The gateway's own (diagnostic) tools
# ---------------------------------------------------------------------------

class ToolError(Exception):
    """A tool call that cannot be made as asked (JSON-RPC invalid params)."""


def _seconds_left(expires_at: int) -> int:
    return max(0, int(expires_at - time.time())) if expires_at else 0


async def _whoami(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    s = settings()
    held = await held_roles_async(caller.token)
    return {
        "username": caller.username,
        "signed_in_through": caller.client,
        "token_audiences": list(caller.audiences),
        # Asked of Keycloak now; null when it gave no answer.
        "application_roles": None if held.roles is None else application_roles(held.roles, s["client_id"]),
        **({"application_roles_error": held.error} if held.roles is None else {}),
        "token_expires_in_s": _seconds_left(caller.expires_at),
        "gateway_audience": s["client_id"],
        "gateway_roles": caller.roles.get(s["client_id"], []),
    }, False


async def _exchange_check(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    audience = arguments.get("audience")
    if not isinstance(audience, str) or not audience.strip() or len(audience) > 200:
        raise ToolError("'audience' must be the Keycloak client id of the application to exchange for.")
    audience = audience.strip()
    result = await exchange_async(caller.token, audience)
    if not result["ok"]:
        return {
            "exchanged": False,
            "audience": audience,
            "error": result["error"],
            "error_description": result.get("error_description", ""),
        }, True
    try:
        # Straight from Keycloak over TLS, and only read to be shown: the
        # application it is for is the one that verifies it.
        claims = jwt.decode(result["access_token"], options={"verify_signature": False})
    except jwt.PyJWTError:
        claims = {}
    exp = claims.get("exp")
    return {
        "exchanged": True,
        "audience": audience,
        "username": first_text(claims.get(keycloak.settings()["username_claim"])),
        "issued_to": first_text(claims.get("azp")),
        "token_audiences": keycloak._audiences(claims),
        "roles": keycloak._client_roles(claims).get(audience, []),
        "token_expires_in_s": _seconds_left(int(exp)) if isinstance(exp, (int, float)) else 0,
    }, False


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    run: Callable[[Caller, dict], Awaitable[tuple[dict, bool]]]
    # The data source it belongs to. Empty for the tools a client is listed.
    source: str = ""
    read_only: bool = True
    # A tool that writes its own log line (the one that calls another tool).
    logs_itself: bool = False


@dataclass(frozen=True)
class Source:
    """A data source: one MCP server behind the gateway, or the gateway
    itself. Its title, description and keywords are what a model reads to
    decide where to look: the code's for the gateway's own source; for a
    registered server, what it reports of itself at ``initialize`` unless
    the admin wrote them in the registry (design D16)."""

    id: str
    title: str
    description: str
    keywords: tuple[str, ...] = ()


_NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}

OWN_SOURCE = Source(
    id=OWN_SERVER,
    title="Gateway diagnostics",
    description="Checks of your own sign-in to this MCP gateway: who it thinks you are, and whether it can reach an application as you.",
    keywords=("diagnostic", "sign-in", "login", "identity", "who am i", "token", "roles", "診斷", "登入", "身分", "權限"),
)

DIAGNOSTIC_TOOLS: tuple[Tool, ...] = (
    Tool(
        name=f"{OWN_SERVER}{SEPARATOR}whoami",
        title="Who the gateway thinks you are",
        description=(
            "Diagnostic. Shows what the MCP gateway read from your sign-in: your username, the program "
            "that signed you in, who the token is for, and your roles per application, as Keycloak says now. "
            "Never shows the token."
        ),
        input_schema=_NO_ARGUMENTS,
        run=_whoami,
        source=OWN_SERVER,
    ),
    Tool(
        name=f"{OWN_SERVER}{SEPARATOR}exchange_check",
        title="Can the gateway reach an application as you",
        description=(
            "Diagnostic. Asks Keycloak to exchange your sign-in for a token the named application accepts "
            "(its Keycloak client id), and shows who that token is for and your roles there. Never shows "
            "the token and calls nothing in the application."
        ),
        input_schema={
            "type": "object",
            "properties": {"audience": {
                "type": "string",
                "description": "The application's Keycloak client id, for example app-a.",
            }},
            "required": ["audience"],
            "additionalProperties": False,
        },
        run=_exchange_check,
        source=OWN_SERVER,
    ),
)


# ---------------------------------------------------------------------------
# The catalogue: what can be found and called (never listed to a client)
# ---------------------------------------------------------------------------

def may_use(server: mcp_servers.Server, roles: dict[str, list[str]]) -> bool:
    """Whether a person with these roles (Keycloak client -> roles, as
    Keycloak says: ``held_roles``) is offered the server: a role of the application's
    client, one of the registry's ``roles`` when it names some. The one
    rule: a search, a call and the preflight all ask it."""
    held = roles.get(server.audience) or []
    return bool(set(held) & set(server.roles)) if server.roles else bool(held)


def servers_for(caller: Caller) -> list[mcp_servers.Server]:
    """The registered servers this caller may use: switched on, and the
    caller holds a role there (``may_use``). None for a caller whose roles
    in the applications are not known (``with_applications`` looks them up)."""
    return [server for server in mcp_servers.enabled() if may_use(server, caller.applications or {})]


def source_of(server: mcp_servers.Server) -> Source:
    """A registered server as a data source: the admin's words, else the
    server's own once this worker has fetched them, else its id alone."""
    kept = mcp_downstream.catalog(server)
    return Source(
        id=server.id,
        title=server.title or (kept.title if kept else "") or server.id,
        description=server.description or (kept.description if kept else ""),
        keywords=server.keywords,
    )


def sources_for(caller: Caller) -> list[Source]:
    """The data sources this caller may use. Everything that finds, names or
    calls a tool starts from this list, so a source the caller holds no role
    in appears nowhere: the gateway's own (``MCP_DIAGNOSTIC_TOOLS``), then
    the registered servers. Reads what the worker has; asks no server."""
    own = [OWN_SOURCE] if settings()["diagnostics"] else []
    return own + [source_of(server) for server in servers_for(caller)]


class Raw(dict):
    """A result that is a server's own ``tools/call`` result, passed on as
    it is and not wrapped as one of the gateway's."""


class SourceFailed(dict):
    """The gateway's answer for a call a server did not answer: what a model
    reads, plus the kind and the status or exception type for the log."""

    kind = ""
    detail = ""


# What a model is told when a call did not reach a result: a fixed sentence
# per kind and the source's id. Never an address, a host or an exception's text.
_FAILURES = {
    mcp_downstream.TIMEOUT: (
        "source_timeout",
        "The data source '{id}' did not answer in time. The call may or may not have been carried out; "
        "it was not sent again.",
    ),
    mcp_downstream.BUSY: ("source_busy", "The data source '{id}' is busy. Try again in a moment."),
    mcp_downstream.TOO_LARGE: (
        "result_too_large",
        "The answer of '{id}' was too large to pass on. Ask for less: fewer rows, a filter, a page.",
    ),
    mcp_downstream.UNAUTHORIZED: (
        "source_refused_credential", "The data source '{id}' did not accept the gateway's credential for you.",
    ),
    mcp_downstream.FORBIDDEN: ("source_refused", "The data source '{id}' refused this request for you."),
    mcp_downstream.EXCHANGE_REFUSED: (
        "no_credential", "The gateway could not get a credential for the data source '{id}' for you.",
    ),
    mcp_downstream.EXCHANGE_UNAVAILABLE: (
        "credential_unavailable", "The gateway cannot get a credential for '{id}' right now. Try again later.",
    ),
    mcp_downstream.RPC_ERROR: (
        "tool_refused",
        "The data source '{id}' refused the call. The tool may have changed: find it again with "
        "gateway__search_tools.",
    ),
}
_UNAVAILABLE = (
    "source_unavailable",
    "The data source '{id}' is not available right now. Try again later, or use another source.",
)


def _failed(server_id: str, kind: str, detail: str = "", said: str = "") -> SourceFailed:
    code, sentence = _FAILURES.get(kind, _UNAVAILABLE)
    out = SourceFailed(error=code, source=server_id, message=sentence.format(id=server_id))
    if said:
        # The server's own JSON-RPC error text: its words for the model.
        out["said"] = said
    out.kind, out.detail = kind, detail
    return out


def _person(caller: Caller) -> mcp_downstream.Person:
    return mcp_downstream.Person(username=caller.username, token=caller.token, exchange=exchange_async)


def _forwarded(server: mcp_servers.Server, remote: mcp_downstream.RemoteTool) -> Tool:
    """A server's tool as the catalogue holds it: the server's id in front
    of its name, and a call that is forwarded."""

    async def run(caller: Caller, arguments: dict) -> tuple[dict, bool]:
        outcome = await mcp_downstream.call(server, remote.name, arguments, _person(caller))
        if outcome.result is not None:
            return Raw(outcome.result), outcome.result.get("isError") is True
        return _failed(server.id, outcome.kind, outcome.error, outcome.message), True

    return Tool(
        name=f"{server.id}{SEPARATOR}{remote.name}",
        title=remote.title or remote.name,
        description=remote.description,
        input_schema=remote.input_schema,
        run=run,
        source=server.id,
        read_only=remote.read_only,
    )


def catalog_for(caller: Caller) -> list[Tool]:
    """The tools of the caller's sources: what a search looks through and
    what ``gateway__call_tool`` may call. Of a registered server: the tools
    this worker has fetched (``load_catalogs`` fetches them)."""
    allowed = {source.id for source in sources_for(caller)}
    tools = [tool for tool in DIAGNOSTIC_TOOLS if tool.source in allowed]
    for server in servers_for(caller):
        kept = mcp_downstream.catalog(server)
        if kept is not None:
            tools.extend(_forwarded(server, remote) for remote in kept.tools)
    return tools


async def load_catalogs(caller: Caller, only: str = "") -> list[str]:
    """See that this worker knows the tools of the caller's servers (of
    ``only``, when given), fetching what it lacks with the caller's own
    exchanged token. The ids of the sources it could not load. Called by the
    tools that search, list and call: never by ``initialize`` or
    ``tools/list``, which must answer without any server."""
    servers = [server for server in servers_for(caller) if not only or server.id == only]
    return await mcp_downstream.load(servers, _person(caller)) if servers else []


# ---------------------------------------------------------------------------
# An admin's *Test connection* of one registered server
# ---------------------------------------------------------------------------

_TEST_TOOLS_NAMED = 12


def _step(step: str, state: str, text: str, fix: str = "") -> dict[str, str]:
    return {"step": step, "state": state, "text": text, **({"fix": fix} if fix else {})}


async def try_source(server: mcp_servers.Server, caller: Caller | None, why_not: str = "") -> dict[str, Any]:
    """What an admin's *Test connection* finds of one registered server,
    switched on or not, as steps of ``{step, state, text[, fix]}`` (state
    ``ok`` / ``warn`` / ``fail`` / ``skip``):

    - ``address``: one request without a token, of which only the status is
      read (``mcp_downstream.reach``);
    - ``role``: whether ``caller``, the admin who pressed the button, would
      be offered the server (``may_use``, by what Keycloak says of them now);
    - ``exchange``: Keycloak exchanges that token for the application's;
    - ``tools``: the server answers ``initialize`` and ``tools/list`` with
      the exchanged token (``mcp_downstream.fetch_catalog``).

    The last two are asked only for a caller who may use the server: the
    server is asked nothing in a name that would not be offered it (``why_not`` says
    why there is no caller at all). **No tool is called**, and nothing the
    worker remembers of the server changes. Never raises; no token, address
    or exception text is in what it returns."""
    steps: list[dict[str, str]] = []
    out: dict[str, Any] = {"id": server.id, "steps": steps, "tools": [], "proved": "nothing"}

    def done() -> dict[str, Any]:
        out["ok"] = not any(step["state"] == "fail" for step in steps)
        return out

    try:
        status = await mcp_downstream.reach(server)
    except mcp_downstream.Failure as exc:
        steps.append(_step(
            "address", "fail",
            f"The address did not answer: {mcp_downstream.KIND_WORDS.get(exc.kind, exc.kind)}"
            + (f" ({exc.error})" if exc.error else "") + ".",
            "The url of the entry, the network path from this host, and the server's certificate "
            "(MCP_CA_FILE names a company CA).",
        ))
        return done()
    except Exception as exc:
        steps.append(_step("address", "fail", f"The address could not be asked ({type(exc).__name__})."))
        return done()
    if status >= 500:
        steps.append(_step("address", "fail", f"The address answered HTTP {status}.", "The server itself: its log says why."))
        return done()
    if status in (401, 403):
        steps.append(_step("address", "ok", f"The address answers, and asks for a token (HTTP {status})."))
    elif 200 <= status < 300:
        steps.append(_step(
            "address", "warn", f"The address answered a request that carried no token (HTTP {status}).",
            "See that the server asks for a token on every request: the gateway is not its only caller.",
        ))
    else:
        steps.append(_step("address", "ok", f"The address answers (HTTP {status} to a request without a token)."))
    out["proved"] = "address"

    token, how = await token_to_try(server, caller, why_not)
    steps.extend(how)
    if not token:
        return done()
    out["proved"] = "exchange"

    try:
        kept = await asyncio.wait_for(
            mcp_downstream.fetch_catalog(server, token), mcp_downstream.CATALOG_TOTAL_S,
        )
    except asyncio.TimeoutError:
        steps.append(_step("tools", "fail", "The server did not list its tools in time."))
        return done()
    except mcp_downstream.Failure as exc:
        said = f": {exc.message}" if exc.message else ""
        steps.append(_step(
            "tools", "fail",
            f"The server did not list its tools: {mcp_downstream.KIND_WORDS.get(exc.kind, exc.kind)}"
            + (f" ({exc.error})" if exc.error else "") + said + ".",
            "docs/mcp-gateway/downstream.md is what a server must keep to.",
        ))
        return done()
    except Exception as exc:
        steps.append(_step("tools", "fail", f"The server's tools could not be read ({type(exc).__name__})."))
        return done()
    names = [tool.name for tool in kept.tools]
    out["tools"] = names
    out["proved"] = "tools"
    if not names:
        steps.append(_step("tools", "warn", "The server answered and lists no tool."))
    else:
        shown = ", ".join(names[:_TEST_TOOLS_NAMED]) + (f" and {len(names) - _TEST_TOOLS_NAMED} more" if len(names) > _TEST_TOOLS_NAMED else "")
        steps.append(_step("tools", "ok", f"The server lists {len(names)} tool{'' if len(names) == 1 else 's'}: {shown}. None was called."))
    if kept.dropped:
        steps.append(_step(
            "tools", "warn",
            f"{kept.dropped} tool{'' if kept.dropped == 1 else 's'} left out: a name or an input schema the gateway does not take, or a name listed twice.",
        ))
    bare = [tool.name for tool in kept.tools if not tool.description]
    if bare:
        steps.append(_step(
            "tools", "warn",
            f"{len(bare)} tool{'' if len(bare) == 1 else 's'} without a description (a search finds a tool by it): "
            + ", ".join(bare[:_TEST_TOOLS_NAMED]) + ".",
        ))
    return done()


async def token_to_try(
    server: mcp_servers.Server, caller: Caller | None, why_not: str = "",
) -> tuple[str, list[dict[str, str]]]:
    """The token a check may ask ``server`` with, in ``caller``'s name, and
    how that went (the steps ``role`` and ``exchange``). "" when there is
    none: nobody signed in, the gateway would not offer them the server, or
    Keycloak refused. Their roles are asked of Keycloak each time, never
    taken from what the worker kept."""
    steps: list[dict[str, str]] = []
    if caller is None:
        steps.append(_step("role", "skip", why_not or "Your sign-in carries no token to test with."))
        return "", steps
    asked = await held_roles_async(caller.token)
    if asked.roles is None:
        steps.append(_step(
            "role", "fail",
            f"Keycloak did not say which roles you hold: {asked.error or 'no reason given'}"
            + (f" ({asked.error_description})" if asked.error_description else "") + ".",
            exchange_hint(asked.error, asked.error_description),
        ))
        return "", steps
    held = asked.roles.get(server.audience) or []
    if not may_use(server, asked.roles):
        wanted = f"one of {', '.join(server.roles)}" if server.roles else "a role"
        steps.append(_step(
            "role", "skip",
            f"Keycloak says you hold {('only ' + ', '.join(held)) if held else 'no role'} in the client "
            f"'{server.audience}' (the entry asks for {wanted}), so the gateway would not offer you this server "
            "and nothing more was asked in your name.",
            "Test it as someone who holds a role there: an owner of the entry on their own dashboard, or the MCP "
            f"preflight script with --token FILE --source {server.id}. If you do hold one, the gateway's own Keycloak client cannot see it: "
            "it needs Full scope allowed On and the built-in 'roles' scope as a default (docs/mcp-gateway/keycloak.md).",
        ))
        return "", steps
    steps.append(_step("role", "ok", f"You hold {', '.join(held)} in the Keycloak client '{server.audience}'."))

    result = await exchange_async(caller.token, server.audience)
    if not result.get("ok"):
        error = str(result.get("error") or "")[:80]
        description = _short(result.get("error_description"))
        steps.append(_step(
            "exchange", "fail",
            f"Keycloak gave no token for '{server.audience}': {error or 'no reason given'}"
            + (f" ({description})" if description else "") + ".",
            exchange_hint(error, description),
        ))
        return "", steps
    steps.append(_step("exchange", "ok", f"Keycloak exchanged your token for one '{server.audience}' accepts."))
    return result["access_token"], steps


_ASCII_WORD = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[㐀-鿿豈-﫿]+")


def _terms(query: str) -> list[str]:
    """The words of a query: ASCII words as they are, and each run of CJK
    characters as its pairs (a run has no spaces to split at), so a Chinese
    question finds a Chinese description without a dictionary."""
    text = query.lower()
    terms = [word for word in _ASCII_WORD.findall(text) if len(word) > 1]
    for run in _CJK_RUN.findall(text):
        terms.extend([run] if len(run) < 3 else [run[i:i + 2] for i in range(len(run) - 1)])
    return list(dict.fromkeys(terms))


def _score(terms: list[str], tool: Tool, source: Source | None) -> int:
    """How well a tool answers the words. What the tool says of itself counts
    more than what its source says (name, then title, then description): a
    source's words are true of every tool in it, so they find the source and
    the tool's own words pick the tool."""
    name, title, description = tool.name.lower(), tool.title.lower(), tool.description.lower()
    of_source = " ".join([source.title, source.description, *source.keywords]).lower() if source else ""
    return sum(
        4 if term in name else 3 if term in title else 2 if term in description else 1 if term in of_source else 0
        for term in terms
    )


def search(caller: Caller, query: str, source: str = "", limit: int = SEARCH_DEFAULT) -> dict:
    """The caller's tools that answer ``query``, best first. With a source
    and no query: that source's tools. In memory, over the catalogue: no
    database and no downstream call."""
    sources = {s.id: s for s in sources_for(caller)}
    tools = [
        t for t in catalog_for(caller)
        # A server that is being left alone after failing is not offered.
        if (not source or t.source == source) and not mcp_downstream.paused(t.source)
    ]
    terms = _terms(query)
    if terms:
        scored = [(_score(terms, t, sources.get(t.source)), t) for t in tools]
        ranked = [t for score, t in sorted(scored, key=lambda pair: (-pair[0], pair[1].name)) if score > 0]
    else:
        ranked = sorted(tools, key=lambda t: t.name)
    out: dict[str, Any] = {
        "tools": [
            {"name": t.name, "source": t.source, "title": t.title, "description": t.description,
             "inputSchema": t.input_schema}
            for t in ranked[:limit]
        ],
        "matches": len(ranked),
    }
    if not ranked:
        out["hint"] = (
            f"No tool matched. Try other words (the kind of data, in English or Chinese), "
            f"or see what there is with {LIST_SOURCES}."
        )
    elif len(ranked) > limit:
        out["hint"] = "More tools matched than are shown: add a word, or name a source."
    else:
        out["hint"] = f"Call one with {CALL_TOOL}: its name, and arguments that follow its inputSchema."
    return out


# ---------------------------------------------------------------------------
# The tools a client is listed (meta-tools): find, name, call
# ---------------------------------------------------------------------------

SEARCH_TOOLS = f"{OWN_SERVER}{SEPARATOR}search_tools"
LIST_SOURCES = f"{OWN_SERVER}{SEPARATOR}list_sources"
CALL_TOOL = f"{OWN_SERVER}{SEPARATOR}call_tool"
# What a client is told of the sources when it connects and lists the tools:
# the same for everyone. Neither may wait for Keycloak, and which sources a
# person has only Keycloak can say.
SOURCES_TEXT = (
    f"Which data sources there are depends on who you are: call {LIST_SOURCES} first to see yours "
    "and what each one holds."
)

# When Keycloak did not say what the caller may use. It names no source: the
# answer is the same for one that exists and one that does not.
_NOT_CHECKED = (
    "Which applications you may use could not be checked at Keycloak just now. Try again in a moment; "
    "if it stays so, sign in to this MCP server again."
)


def _access_unknown() -> dict[str, str]:
    return {"error": "access_unknown", "message": _NOT_CHECKED}


async def _search_tools(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    query = arguments.get("query", "")
    source = arguments.get("source", "")
    limit = arguments.get("limit", SEARCH_DEFAULT)
    if not isinstance(query, str) or len(query) > _QUERY_MAX:
        raise ToolError(f"'query' must be text of at most {_QUERY_MAX} characters.")
    if not isinstance(source, str) or len(source) > 100:
        raise ToolError("'source' must be the id of a data source.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= SEARCH_MAX:
        raise ToolError(f"'limit' must be a number from 1 to {SEARCH_MAX}.")
    query, source = query.strip(), source.strip()
    if not query and not source:
        raise ToolError("Give 'query' (what you are looking for), or 'source' to see one source's tools.")
    if source != OWN_SERVER:
        caller = await with_applications(caller)
        if source and caller.applications is None:
            return _access_unknown(), True
    if source and source not in {s.id for s in sources_for(caller)}:
        # The same answer for a source that does not exist and one the
        # caller may not use: a search must not tell which systems there are.
        return {"error": "unknown_source",
                "message": f"Unknown data source. See yours with {LIST_SOURCES}."}, True
    missing = await load_catalogs(caller, source)
    missing += [s.id for s in servers_for(caller)
                if (not source or s.id == source) and s.id not in missing and mcp_downstream.paused(s.id)]
    found = search(caller, query, source, limit)
    if missing:
        found["not_loaded"] = sorted(missing)
        found["hint"] += (
            f" {len(missing)} data source{'' if len(missing) == 1 else 's'} could not be reached just now "
            "and was not searched: try again in a moment."
        )
    if source != OWN_SERVER and caller.applications is None:
        found["not_checked"] = _NOT_CHECKED
    return found, False


async def _list_sources(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    caller = await with_applications(caller)
    missing = set(await load_catalogs(caller))
    counts: dict[str, int] = {}
    for tool in catalog_for(caller):
        counts[tool.source] = counts.get(tool.source, 0) + 1
    sources = []
    for s in sources_for(caller):
        entry: dict[str, Any] = {"id": s.id, "title": s.title, "description": s.description,
                                 "tools": counts.get(s.id, 0)}
        if s.id in missing:
            entry["note"] = "Could not be reached just now: its tools are not known yet."
        elif mcp_downstream.paused(s.id):
            entry["note"] = "Not answering just now."
        sources.append(entry)
    out: dict[str, Any] = {"sources": sources}
    if caller.applications is None:
        out["not_checked"] = _NOT_CHECKED
    return out, False


async def _call_found_tool(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    """Call a tool of the caller's catalogue. What goes wrong with the tool
    asked for is a tool result, never a protocol error: a model reads it and
    searches again or corrects its arguments."""
    name = arguments.get("name")
    inner = arguments.get("arguments")
    if inner is None:
        inner = {}
    if not isinstance(name, str) or not isinstance(inner, dict):
        raise ToolError("'name' must be a tool's name and 'arguments' an object.")
    # The source a name says it is of, when the caller may use it: this
    # worker may not have its tools yet (the search ran on another one).
    prefix = name.split(SEPARATOR, 1)[0] if SEPARATOR in name else ""
    if prefix and prefix != OWN_SERVER:
        caller = await with_applications(caller)
        if caller.applications is None:
            # Whatever the name: not whether there is such a source.
            logger.info("MCP tool call | user={} client={} tool=unknown ok=False kind=access_unknown",
                        caller.username, caller.client or "-")
            return _access_unknown(), True
    server = next((s for s in servers_for(caller) if s.id == prefix), None)
    # A catalogue past its time is good enough to call from: only a missing
    # one is fetched here, so a call does not wait for a refresh.
    not_loaded = (
        server is not None and mcp_downstream.catalog(server) is None
        and bool(await load_catalogs(caller, server.id))
    )
    tool = next((t for t in catalog_for(caller) if t.name == name), None)
    if tool is None and server is not None and (not_loaded or mcp_downstream.paused(server.id)):
        # Its tools could not be read, so whether this is one is not known.
        logger.info("MCP tool call | user={} client={} tool=unknown source={} ok=False kind=not_loaded",
                    caller.username, caller.client or "-", server.id)
        return _failed(server.id, mcp_downstream.PAUSED), True
    if tool is None:
        # Not there and not allowed are one answer, and the name the client
        # sent is its text: not ours to log.
        logger.info("MCP tool call | user={} client={} tool=unknown", caller.username, caller.client or "-")
        return {"error": "unknown_tool",
                "message": f"Unknown tool. Find tools with {SEARCH_TOOLS} and use the name it returns."}, True
    started = time.monotonic()
    try:
        content, is_error = await tool.run(caller, inner)
    except ToolError as exc:
        content, is_error = {"error": "invalid_arguments", "message": str(exc)}, True
    # One line a call, under the tool that ran: who, which tool, whether it
    # worked, how long, and for a server that did not answer the kind of
    # failure. Never the arguments or the result.
    logger.info(
        "MCP tool call | user={} client={} tool={} ok={} ms={}{}",
        caller.username, caller.client or "-", tool.name, not is_error,
        int((time.monotonic() - started) * 1000),
        f" kind={content.kind} error={content.detail or '-'}" if isinstance(content, SourceFailed) else "",
    )
    return content, is_error


def listed_tools() -> list[Tool]:
    """The tools a client is listed: the gateway's own, the same three for
    everyone however many data sources there are."""
    return [
        Tool(
            name=SEARCH_TOOLS,
            title="Find a tool",
            description=(
                "Find tools in the company's data sources by what you need (the kind of data, a system's name). "
                f"Returns each tool's name, description and inputSchema; then call it with {CALL_TOOL}. "
                "Search before you say something cannot be looked up.\n\n" + SOURCES_TEXT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What you are looking for, in a few words."},
                    "source": {"type": "string", "description": "Optional: only this data source (its id)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": SEARCH_MAX,
                              "description": f"How many tools to return (default {SEARCH_DEFAULT})."},
                },
                "additionalProperties": False,
            },
            run=_search_tools,
        ),
        Tool(
            name=LIST_SOURCES,
            title="The data sources you can use",
            description="Lists the data sources you may use, each with its id, what it holds and how many tools it has.",
            input_schema=_NO_ARGUMENTS,
            run=_list_sources,
        ),
        Tool(
            name=CALL_TOOL,
            title="Call a tool that was found",
            description=(
                f"Calls a tool by the name {SEARCH_TOOLS} returned, as you. 'arguments' must follow that "
                "tool's inputSchema. The tool's own result, or its error, comes back as it is."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The tool's full name, for example app-a__search_orders."},
                    "arguments": {"type": "object", "description": "The tool's arguments, per its inputSchema."},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            run=_call_found_tool,
            # It can call whatever a registered server has, which may write;
            # the gateway's own tools only read.
            read_only=not mcp_servers.enabled(),
            logs_itself=True,
        ),
    ]


# ---------------------------------------------------------------------------
# MCP messages (JSON-RPC 2.0), stateless
# ---------------------------------------------------------------------------

def error(message_id: Any, code: int, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


def _result(message_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _initialize(params: dict) -> dict:
    asked = params.get("protocolVersion")
    return {
        "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "title": "LLM Gateway MCP (beta)", "version": GATEWAY_VERSION},
        "instructions": (
            "One endpoint in front of the company's data sources (beta). Their tools are not listed: "
            f"find one with {SEARCH_TOOLS}, then call it with {CALL_TOOL} by the name the search "
            "returned (<source>__<tool>) and arguments that follow its inputSchema. If nothing "
            "matches, search again with other words.\n\n" + SOURCES_TEXT
        ),
    }


def _tool_entry(tool: Tool) -> dict:
    return {
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "annotations": {"readOnlyHint": tool.read_only, "openWorldHint": False},
    }


async def _call_tool(params: dict, caller: Caller) -> dict:
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise ToolError("'name' must be a string and 'arguments' an object.")
    tool = next((t for t in listed_tools() if t.name == name), None)
    if tool is None:
        # Not the name the client sent: that is its text, not ours to log.
        logger.info("MCP tool call | user={} client={} tool=unknown", caller.username, caller.client or "-")
        raise ToolError("Unknown tool.")
    content, is_error = await tool.run(caller, arguments)
    if not tool.logs_itself:
        logger.info(
            "MCP tool call | user={} client={} tool={} ok={}",
            caller.username, caller.client or "-", tool.name, not is_error,
        )
    if isinstance(content, Raw):
        # A server's own result, as it is: the gateway neither reads nor
        # rewrites what a tool answered.
        return dict(content)
    return {
        "content": [{"type": "text", "text": json.dumps(content, ensure_ascii=False, indent=2)}],
        "structuredContent": content,
        "isError": is_error,
    }


async def handle(message: Any, caller: Caller) -> dict | None:
    """Answer one MCP message. None when it wants no answer (a notification,
    or a response to something the gateway never asks)."""
    if isinstance(message, list):
        return error(None, INVALID_REQUEST, "Batches are not supported: send one message per request.")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return error(None, INVALID_REQUEST, "Not a JSON-RPC 2.0 message.")
    method = message.get("method")
    if "id" not in message or not isinstance(method, str):
        return None
    message_id = message["id"]
    if not isinstance(message_id, (str, int)) or isinstance(message_id, bool):
        return error(None, INVALID_REQUEST, "'id' must be a string or a number.")
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return error(message_id, INVALID_PARAMS, "'params' must be an object.")
    if method not in METHODS:
        return error(message_id, METHOD_NOT_FOUND, "Method not found.")

    try:
        if method == "initialize":
            return _result(message_id, _initialize(params))
        if method == "ping":
            return _result(message_id, {})
        if method == "tools/list":
            return _result(message_id, {"tools": [_tool_entry(t) for t in listed_tools()]})
        if method == "tools/call":
            return _result(message_id, await _call_tool(params, caller))
    except ToolError as exc:
        return error(message_id, INVALID_PARAMS, str(exc))
    except Exception as exc:
        logger.error("MCP message failed | user={} method={} error={}", caller.username, method, type(exc).__name__)
        return error(message_id, INTERNAL_ERROR, "The gateway could not answer this message.")
    return error(message_id, METHOD_NOT_FOUND, "Method not found.")
