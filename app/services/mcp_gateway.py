"""
MCP gateway (beta): one MCP endpoint in front of the MCP servers of other
applications. Design, flows and phases: ``docs/design/mcp-gateway.md``.

What is here now is the part the Keycloak set-up is tested against, and
nothing behind it yet (no downstream is forwarded to):

- who the caller is: a Keycloak access token issued for the gateway's MCP
  audience (``keycloak.decode_for``), never an API key, of a person who
  holds the gateway's own ``read`` role, as on the web UI;
- the MCP messages a client needs to connect and list tools (``initialize``,
  ``ping``, ``tools/list``, ``tools/call``), stateless: no session, one
  answer per POST;
- two diagnostic tools, so the whole sign-in can be seen from a client:
  ``gateway__whoami`` (what the gateway read from the token) and
  ``gateway__exchange_check`` (whether Keycloak exchanges the caller's token
  for one a named application accepts: RFC 8693, the call the gateway will
  make before it forwards a tool call).

Off unless ``MCP_GATEWAY_ENABLED`` is on and sign-in is Keycloak
(``SSO_PROVIDER=keycloak``): the accounts are the ones the web UI's sign-in
makes, under the same usernames.

This module knows no request and no router: it takes a ``Caller`` and a
parsed message and returns the answer. A token is never logged and never
part of an answer; nothing here is billed.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx
import jwt

from app.core import auth, keycloak
from app.core.api_versions import GATEWAY_VERSION
from app.core.logger import logger

# The MCP revisions this endpoint answers, newest first. A client that asks
# for another one is offered the newest, as the specification says.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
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
_DETAIL_MAX = 300
_TRUE = frozenset({"1", "true", "on", "yes"})
_FALSE = frozenset({"0", "false", "off", "no"})

# JSON-RPC 2.0 error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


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
        # The Keycloak client that stands for this endpoint: the audience a
        # caller's token must carry, and who the gateway is when it asks
        # Keycloak to exchange one.
        "client_id": os.getenv("MCP_KEYCLOAK_CLIENT_ID", "").strip() or "gateway-mcp",
        "client_secret": os.getenv("MCP_KEYCLOAK_CLIENT_SECRET", "").strip(),
        # The programs (Keycloak clients, the token's ``azp``) that may bring
        # a person here. Empty: any client whose token has the audience.
        "allowed_clients": [
            c.strip() for c in os.getenv("MCP_ALLOWED_CLIENTS", "").split(",") if c.strip()
        ],
        # https://<gateway>/mcp as clients reach it. Empty: taken from the request.
        "public_url": os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/"),
        "scopes": os.getenv("MCP_SCOPES", "").split(),
        "diagnostics": os.getenv("MCP_DIAGNOSTIC_TOOLS", "").strip().lower() not in _FALSE,
        "issuer": kc["issuer"],
        # The web sign-in's client (KEYCLOAK_CLIENT_ID): the gateway's own
        # roles are its roles, and a caller needs ``read`` there as on the web UI.
        "sign_in_client": kc["client_id"],
        "token_url": token_url,
        "ca_file": kc["ca_file"],
    }


def unavailable_reason(s: dict[str, Any] | None = None) -> str | None:
    """Why the endpoint is not served, or None when it is. Anything that is
    not clearly "on and able to work" is off."""
    s = s or settings()
    if not s["enabled"]:
        return "MCP_GATEWAY_ENABLED is not on"
    if auth.sso_provider() != "keycloak":
        return "sign-in is not Keycloak (SSO_PROVIDER)"
    if not s["issuer"]:
        return "KEYCLOAK_ISSUER_URL is not set"
    if s["client_id"] == s["sign_in_client"]:
        # One client for both would make every web sign-in an MCP token and
        # every MCP token a web sign-in: the two audiences must differ.
        return "MCP_KEYCLOAK_CLIENT_ID is the web sign-in's client (KEYCLOAK_CLIENT_ID): it must be a client of its own"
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
            "MCP gateway (beta): on | audience={} allowed_clients={} exchange={}",
            s["client_id"], ",".join(s["allowed_clients"]) or "any",
            "configured" if s["client_secret"] else "no client secret",
        )
    elif s["enabled"]:
        logger.error("MCP gateway (beta): MCP_GATEWAY_ENABLED is on but it is not served: {}", reason)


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
    roles: dict[str, list[str]]  # Keycloak client -> the person's roles there
    expires_at: int
    # Kept for the exchange only. Never logged, never returned.
    token: str = field(repr=False, compare=False)


def caller_from(payload: dict, token: str) -> Caller:
    return Caller(
        username=payload["sub"],
        client=payload.get("client") or "",
        audiences=tuple(payload.get("audiences") or ()),
        roles=dict(payload.get("roles") or {}),
        expires_at=int(payload.get("expires_at") or 0),
        token=token,
    )


# ---------------------------------------------------------------------------
# Token exchange (RFC 8693)
# ---------------------------------------------------------------------------

def _post_token(url: str, data: dict[str, str], ca_file: str) -> httpx.Response:
    """POST to Keycloak's token endpoint. Blocking: call it from a thread."""
    verify: Any = ssl.create_default_context(cafile=ca_file) if ca_file else True
    return httpx.post(url, data=data, timeout=_TOKEN_TIMEOUT_S, verify=verify)


def _short(value: Any) -> str:
    return value.strip()[:_DETAIL_MAX] if isinstance(value, str) else ""


async def exchange_async(subject_token: str, audience: str) -> dict[str, Any]:
    """``exchange`` from the event loop, on the exchange's own threads."""
    return await asyncio.get_running_loop().run_in_executor(_exchange_pool, exchange, subject_token, audience)


def exchange(subject_token: str, audience: str) -> dict[str, Any]:
    """Ask Keycloak for a token ``audience`` accepts, for the person
    ``subject_token`` names. Blocking (async callers use ``exchange_async``).
    Never raises.

    ``{"ok": True, "access_token", "expires_in"}`` or
    ``{"ok": False, "error", "error_description"}``: Keycloak's own two
    fields when it refused, the kind of failure when it was not reached. The
    client secret and the response body are never part of either.
    """
    s = settings()
    if not s["client_secret"]:
        return {"ok": False, "error": "not_configured",
                "error_description": "MCP_KEYCLOAK_CLIENT_SECRET is not set: the gateway cannot ask Keycloak."}
    if not s["token_url"]:
        return {"ok": False, "error": "not_configured", "error_description": "Keycloak's token endpoint is not known."}
    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": s["client_id"],
        "client_secret": s["client_secret"],
        "subject_token": subject_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "audience": audience,
    }
    try:
        resp = _post_token(s["token_url"], data, s["ca_file"])
    except Exception as exc:
        logger.error("MCP token exchange failed | audience={} error={}", audience, type(exc).__name__)
        return {"ok": False, "error": "unreachable",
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
    logger.warning("MCP token exchange refused | audience={} status={} error={}", audience, resp.status_code, error)
    return {"ok": False, "status": resp.status_code, "error": error,
            "error_description": _short(body.get("error_description"))}


# ---------------------------------------------------------------------------
# The gateway's own (diagnostic) tools
# ---------------------------------------------------------------------------

class ToolError(Exception):
    """A tool call that cannot be made as asked (JSON-RPC invalid params)."""


def _seconds_left(expires_at: int) -> int:
    return max(0, int(expires_at - time.time())) if expires_at else 0


async def _whoami(caller: Caller, arguments: dict) -> tuple[dict, bool]:
    s = settings()
    return {
        "username": caller.username,
        "signed_in_through": caller.client,
        "token_audiences": list(caller.audiences),
        "roles": caller.roles,
        "token_expires_in_s": _seconds_left(caller.expires_at),
        "gateway_audience": s["client_id"],
        "gateway_roles": caller.roles.get(s["sign_in_client"], []),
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
        "username": keycloak._text(claims.get(keycloak.settings()["username_claim"])),
        "issued_to": keycloak._text(claims.get("azp")),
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


_NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}

DIAGNOSTIC_TOOLS: tuple[Tool, ...] = (
    Tool(
        name=f"{OWN_SERVER}{SEPARATOR}whoami",
        title="Who the gateway thinks you are",
        description=(
            "Diagnostic. Shows what the MCP gateway read from your sign-in: your username, the program "
            "that signed you in, who the token is for, and your roles per application. Never shows the token."
        ),
        input_schema=_NO_ARGUMENTS,
        run=_whoami,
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
    ),
)


def tools_for(caller: Caller) -> list[Tool]:
    """The tools this caller is shown. Until downstream servers are
    forwarded to, the gateway's own diagnostic ones (``MCP_DIAGNOSTIC_TOOLS``)."""
    return list(DIAGNOSTIC_TOOLS) if settings()["diagnostics"] else []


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
            "One endpoint in front of the company's MCP servers. Tools are named <server>__<tool>. "
            "This is a beta: only the gateway's own diagnostic tools are served so far."
        ),
    }


def _tool_entry(tool: Tool) -> dict:
    return {
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    }


async def _call_tool(params: dict, caller: Caller) -> dict:
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise ToolError("'name' must be a string and 'arguments' an object.")
    tool = next((t for t in tools_for(caller) if t.name == name), None)
    if tool is None:
        # Not the name the client sent: that is its text, not ours to log.
        logger.info("MCP tool call | user={} client={} tool=unknown", caller.username, caller.client or "-")
        raise ToolError("Unknown tool.")
    content, is_error = await tool.run(caller, arguments)
    logger.info(
        "MCP tool call | user={} client={} tool={} ok={}",
        caller.username, caller.client or "-", tool.name, not is_error,
    )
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

    try:
        if method == "initialize":
            return _result(message_id, _initialize(params))
        if method == "ping":
            return _result(message_id, {})
        if method == "tools/list":
            return _result(message_id, {"tools": [_tool_entry(t) for t in tools_for(caller)]})
        if method == "tools/call":
            return _result(message_id, await _call_tool(params, caller))
    except ToolError as exc:
        return error(message_id, INVALID_PARAMS, str(exc))
    except Exception as exc:
        logger.error("MCP message failed | user={} method={} error={}", caller.username, method, type(exc).__name__)
        return error(message_id, INTERNAL_ERROR, "The gateway could not answer this message.")
    return error(message_id, METHOD_NOT_FOUND, "Method not found.")
