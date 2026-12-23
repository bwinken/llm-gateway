"""
The dashboard's *MCP* section (beta), the part that does something: the two
checks a person runs of an MCP server they look after (the registry's
``owners``, assigned by an admin). The same checks as on the admin's MCP
gateway panel, run with the owner's own sign-in.

Not here, on purpose: any route that changes an entry or its switch. The
address decides where the gateway sends an exchanged token, so it is an
admin's.
"""

from __future__ import annotations

from fastapi import HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.core import api_docs
from app.core.auth import get_web_user
from app.core.logger import logger
from app.models.schema import User
from app.routers.dashboard.common import router
from app.services import audit, mcp_contract, mcp_gateway, mcp_servers, mcp_view

_ANSWERS = {
    404: {"description": "The MCP gateway is off, or the account looks after no server of this id."},
    409: {"description": "A check of this server is already running."},
}


def _mine(user: User, server_id: str) -> mcp_servers.Server:
    server = mcp_view.owned(user.username, server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="You look after no MCP server of this id.")
    return server


async def _checked(server: mcp_servers.Server, request: Request, check) -> dict:
    try:
        with mcp_view.one_check(server.id):
            caller, why_not = await run_in_threadpool(
                mcp_view.signed_in_caller, request.headers.get("authorization"))
            return await check(server, caller, why_not)
    except mcp_view.Busy:
        raise HTTPException(status_code=409, detail="A check of this server is already running. Try again in a minute.")


@router.post(
    "/dashboard/mcp-servers/{server_id}/test", summary="Test an MCP server the caller looks after",
    responses={**api_docs.answers(api_docs.McpServerTest), **_ANSWERS},
)
async def test_owned_mcp_server(
    server_id: str,
    request: Request,
    user: User = Security(get_web_user, scopes=["read"]),
):
    """Whether the gateway reaches an MCP server and reads its tools as the signed-in person, who looks after it. Beta.

    **Sign-in.** SSO only: the session cookie, which the proxy in front turns into the access token. An API key is not accepted.

    **Response**

    | Key | Type | Meaning |
    |---|---|---|
    | `id` | string | The server |
    | `ok` | bool | No step failed |
    | `proved` | string | How far it got: `nothing`, `address` or `tools` |
    | `tools` | list | The names of the tools it lists |
    | `steps` | list | Each step: `step`, `state` (`ok`, `warn`, `fail`, `skip`), `text` and sometimes `fix` |

    **Limits and things to know**

    - Only for a server an administrator assigned to the account. The address is the registered one.
    - No tool is called. A server that is switched off is tested all the same.
    - The person needs a role in the application, as for using it; without one only the address is asked.
    - One check of a server at a time. In the audit log.
    - Refused (403) when another site's page sent it.

    **Errors**

    | Status | When |
    |---|---|
    | 404 | The MCP gateway is off, or the account looks after no server of this id |
    | 409 | A check of this server is already running |
    """
    server = _mine(user, server_id)
    result = await _checked(server, request, mcp_gateway.try_source)
    audit.note(mcp_server=server.id, mcp_server_test=result["proved"])
    logger.info("MCP server tested by its owner | id={} proved={} ok={} user={}", server.id, result["proved"],
                result["ok"], user.username)
    return JSONResponse(result)


@router.post(
    "/dashboard/mcp-servers/{server_id}/contract", summary="Check an MCP server the caller looks after against the contract",
    responses={**api_docs.answers(api_docs.McpServerContract), **_ANSWERS},
)
async def check_owned_mcp_contract(
    server_id: str,
    request: Request,
    user: User = Security(get_web_user, scopes=["read"]),
):
    """Whether an MCP server the signed-in person looks after is built as the gateway asks, point by point. Beta.

    **Sign-in.** SSO only: the session cookie, which the proxy in front turns into the access token. An API key is not accepted.

    **Response**

    | Key | Type | Meaning |
    |---|---|---|
    | `id` | string | The server |
    | `ok` | bool | No point failed |
    | `complete` | bool | Every point that can be checked from here was |
    | `access` | list | How the person's own access went: role and token exchange |
    | `steps` | list | Each finding: `point`, `title`, `state` (`ok`, `warn`, `fail`, `skip`), `text` and sometimes `fix` |
    | `manual` | list | What cannot be seen from here and its team has to show: `point`, `title`, `text` |

    **Limits and things to know**

    - Only for a server an administrator assigned to the account. The address is the registered one.
    - No tool is called: it reads the tool list, also without a token and with a token whose signature is
      spoilt, which the server must refuse.
    - The person needs a role in the application; without one only the request without a token is made.
    - One check of a server at a time; it takes up to 40 seconds. In the audit log.
    - Refused (403) when another site's page sent it.

    **Errors**

    | Status | When |
    |---|---|
    | 404 | The MCP gateway is off, or the account looks after no server of this id |
    | 409 | A check of this server is already running |
    """
    server = _mine(user, server_id)
    result = await _checked(server, request, mcp_contract.check)
    audit.note(mcp_server=server.id, mcp_server_contract="ok" if result["ok"] else "failed")
    logger.info("MCP server contract checked by its owner | id={} ok={} complete={} user={}", server.id, result["ok"],
                result["complete"], user.username)
    return JSONResponse(result)
