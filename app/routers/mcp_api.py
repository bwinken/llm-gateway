"""
The MCP gateway's endpoint (beta).

    POST /mcp      one MCP message in (JSON-RPC 2.0), its answer out

One endpoint for every MCP client (a coding agent, a desktop app, a chat
page's backend), in front of the MCP servers of other applications. The
design, the sign-in flow and the phases are in ``docs/design/mcp-gateway.md``;
what is served so far is in ``app/services/mcp_gateway.py``.

Sign-in is a Keycloak access token issued for the gateway's MCP audience
(``MCP_KEYCLOAK_CLIENT_ID``), and nothing else:

- not an API key: a key is long-lived, and what this endpoint will open is
  the data a person may read in other applications, not a budget;
- not the token of the web sign-in client (``KEYCLOAK_CLIENT_ID``): that one
  opens the dashboard's data and ``POST /auth/api-key``, and a token on a
  desk for MCP must open MCP only. The two are told apart by audience.

An unauthenticated request is answered ``401`` with the address of the
sign-in metadata (``GET /.well-known/oauth-protected-resource/mcp``, served
by ``health_api`` with the other routes that take no credential), never a
redirect: that is how an MCP client finds where to sign in. So this path
needs its own nginx ``location /mcp`` with no oauth2-proxy in front.

Stateless: no session id is issued, a ``GET`` (the server's event stream) is
a 405, and every POST is answered with one JSON body.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import Session

from app.core import auth, deps, keycloak
from app.core.logger import logger
from app.services import mcp_gateway

_ERRORS: dict[int | str, dict] = {
    401: {"description": "No access token, or one that is expired, was not issued for the gateway's MCP "
                         "audience, or is not a token at all (an API key is not accepted here). The "
                         "`WWW-Authenticate` header names the sign-in metadata (`resource_metadata`)."},
    403: {"description": "The person lacks the gateway's `read` role; the account is disabled; the name is a "
                         "service account's; the program that signed the person in is not one this gateway "
                         "accepts (`MCP_ALLOWED_CLIENTS`); or the token would also pass as a web sign-in."},
    404: {"description": "The MCP gateway is not switched on at this site."},
}

router = APIRouter(tags=["mcp"], responses=_ERRORS)
_bearer = HTTPBearer(auto_error=False)

_MAX_BODY_BYTES = 1_000_000

# Who may use the gateway at all, as on the web UI (``get_web_user`` with
# ``scopes=["read"]``, which ``admin`` also satisfies): a role of the web
# sign-in's client, which the MCP token must carry too.
_GATEWAY_ROLES = frozenset({"read", "admin"})


def _unauthorized(request: Request, detail: str, *, invalid: bool) -> HTTPException:
    challenge = f'Bearer resource_metadata="{mcp_gateway.metadata_url(str(request.base_url))}"'
    if invalid:
        challenge += ', error="invalid_token"'
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": challenge},
    )


def get_mcp_caller(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> mcp_gateway.Caller:
    """Auth for the MCP endpoint: the person a Keycloak access token names.

    Plain ``def`` (FastAPI's threadpool): the realm's keys may be read over
    HTTP, which never happens on the event loop. Its own short-lived
    session, like every API auth, so nothing is held while a tool runs.

    No IP allowlist and no failed-auth throttle: both are about API keys
    (the list guards them; the throttle counts guesses at them), and a
    signed token cannot be guessed.

    Who gets in is who gets into the gateway's web UI: the person must hold
    the ``read`` (or ``admin``) role of the web sign-in's client, read from
    this token. Without it nothing is created: MCP is no way round the
    gateway's own permission. The account is then found or created by
    ``auth._sync_user``, the one place accounts are made, which also refuses
    a service account's name.

    The token carries those roles and still must not *be* a web sign-in: one
    whose ``aud`` also names the web sign-in's client would open the
    dashboard's data and ``POST /auth/api-key`` (an API key) from wherever
    an MCP client keeps it. That is a mistake in the realm (the ``roles``
    client scope left on the sign-in client adds it), and it is refused
    here so that it shows the first time the set-up is tried.
    """
    s = mcp_gateway.settings()
    if mcp_gateway.unavailable_reason(s) is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    token = credentials.credentials if credentials is not None else ""
    if not token:
        raise _unauthorized(request, "Missing access token.", invalid=False)

    payload = keycloak.decode_for(token, s["client_id"])
    if payload is None:
        raise _unauthorized(request, "Invalid access token.", invalid=True)
    client = payload.get("client") or ""
    if s["allowed_clients"] and client not in s["allowed_clients"]:
        logger.warning("MCP sign-in rejected: client not accepted | user={} client={!r}", payload["sub"], client)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The program that signed you in is not one this gateway accepts.",
        )

    if s["sign_in_client"] in payload["audiences"]:
        logger.error(
            "MCP sign-in rejected: the token's aud also names the web sign-in client '{}' | user={} client={!r}. "
            "Such a token opens the dashboard's data and POST /auth/api-key: take the 'roles' client scope "
            "(its audience resolve mapper) off the client that signs people in for MCP.",
            s["sign_in_client"], payload["sub"], client,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This token would also pass as a web sign-in. The realm's set-up for MCP needs correcting.",
        )
    if not _GATEWAY_ROLES & set(payload["roles"].get(s["sign_in_client"], [])):
        logger.warning("MCP sign-in rejected: no 'read' role | user={} client={!r}", payload["sub"], client)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient scope: 'read' required.")

    with Session(deps.engine) as session:
        user = auth._sync_user(session, payload["sub"], payload.get("display_name") or "", payload.get("org_code") or "")
    if user.is_disabled:
        logger.warning("MCP sign-in rejected: user '{}' is disabled", user.username)
        raise auth.AccountDisabledError(user.username)
    return mcp_gateway.caller_from({**payload, "sub": user.username}, token)


@router.post("/mcp", summary="The MCP endpoint (beta): tools over Streamable HTTP")
async def mcp_endpoint(
    request: Request,
    caller: mcp_gateway.Caller = Depends(get_mcp_caller),
) -> Response:
    """One MCP message in, its answer out: what an MCP client (a coding agent, a desktop app) connects to.

    **Sign-in.** A Keycloak access token issued for the gateway's MCP audience, of a person who holds
    the gateway's `read` role (the one the dashboard asks for):
    `Authorization: Bearer <access token>`. Not an API key, and not the token of the web sign-in. A
    client finds where to sign in from the `401`: its `WWW-Authenticate` header names
    `GET /.well-known/oauth-protected-resource/mcp`.

    **Body.** One JSON-RPC 2.0 message of the Model Context Protocol (Streamable HTTP), as the
    protocol defines it; the gateway does not copy that schema here. It answers these methods:

    | Method | Answer |
    |---|---|
    | `initialize` | The protocol revision (`2025-11-25`, `2025-06-18` or `2025-03-26`; the newest when the client asks for another), `capabilities.tools`, `serverInfo` |
    | `ping` | `{}` |
    | `tools/list` | The gateway's own three tools, the same however many data sources are behind it |
    | `tools/call` | The tool's result: `content`, `structuredContent`, `isError` |

    The three tools (meta-tools): a data source's tools are not listed, they are found and then called.

    | Tool | Arguments | Result |
    |---|---|---|
    | `gateway__search_tools` | `query` (at most 200 characters), `source` (optional), `limit` (1 to 10, default 5) | Up to `limit` tools of the caller's data sources, best first: `name` (`<source>__<tool>`), `source`, `title`, `description`, `inputSchema`; `matches`, `hint` |
    | `gateway__list_sources` | none | The data sources the caller may use: `id`, `title`, `description`, `tools` |
    | `gateway__call_tool` | `name` (as the search returned it), `arguments` (per that tool's `inputSchema`) | That tool's own result |

    **Response.** `200` with one JSON-RPC response (`application/json`, never an event stream), or
    `202` with no body for a notification. A protocol error is a `200` whose body is a JSON-RPC
    `error` (`-32601` unknown method, `-32602` unknown tool or bad arguments, `-32600` a batch).

    **Limits and things to know**

    - Beta: it may change or go without notice, and is not part of the `v1` promise.
    - One data source so far, the gateway's own (`gateway`), with two diagnostic tools:
      `gateway__whoami` (what the gateway read from the sign-in) and `gateway__exchange_check`
      (whether Keycloak gives the gateway a token an application accepts for the caller). Neither
      shows a token. Like every source's tools they are found with `gateway__search_tools` and
      called through `gateway__call_tool`, not by their own name.
    - The search is by keywords, over the tools of the sources the caller may use and no others; its
      description and the `initialize` instructions name those sources (the count, when they are many).
    - A tool that is not there, or arguments it refuses, come back from `gateway__call_tool` as a
      tool result with `isError`, not as a JSON-RPC error: a model reads it and tries again.
    - Stateless: no `Mcp-Session-Id`, no server-sent events (`GET /mcp` is a 405), one message per
      request (no batches), a body of at most 1 MB.
    - Who may use it is who may use the dashboard: the `read` role of the gateway's sign-in client,
      which the token must carry (`resource_access`).
    - A first sign-in creates the account, as a first visit to the dashboard does.
    - Never billed, and no API key opens it.

    **Errors**

    | Status | When |
    |---|---|
    | 400 | The body is not JSON (a JSON-RPC `-32700`) |
    | 401 | No token, or one that does not verify or is for another audience |
    | 403 | No `read` role; a disabled account; a service account's name; a sign-in program the gateway does not accept; a token that would also pass as a web sign-in |
    | 404 | The MCP gateway is not switched on |
    | 413 | A body over 1 MB |
    """
    # Read with the limit, not checked after: the proxy in front may allow
    # far larger bodies (the model API's), and a message never needs them.
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Message too large.")
    try:
        message = json.loads(raw)
    except ValueError:
        return JSONResponse(
            mcp_gateway.error(None, mcp_gateway.PARSE_ERROR, "The body is not JSON."), status_code=400,
        )
    answer = await mcp_gateway.handle(message, caller)
    if answer is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    return JSONResponse(answer)
