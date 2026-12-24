"""
The admin's **MCP gateway** panel (``GET /admin/mcp``), a page of its own
beside the LLM gateway's (``/admin``): what the MCP gateway depends on, as a
row of lights and a card each (``system_status.MCP_CARDS``), and the MCP
servers registered behind it (``mcp_servers.toml``): its entries, one
server's *Test connection* and *Check contract*, and the *Sign-in check*. Everything of the MCP gateway an admin sets up is
here, and nothing of it is on ``/admin``.
"""

from __future__ import annotations

from fastapi import Depends, Form, HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlmodel import Session, select

from app.core.auth import get_web_user
from app.core.database import get_session
from app.core.logger import logger
from app.core.util import wants_json
from app.models.schema import User
from app.routers.admin.common import router, templates
from app.services import audit, mcp_contract, mcp_gateway, mcp_preflight, mcp_servers, mcp_view
from app.services import system_status as status_view


def _mcp_status(session: Session) -> dict:
    """The panel's lights and cards. Never raises: a status that cannot be
    read must not take the page, and its editor, down."""
    try:
        return status_view.build(session, cards_of=status_view.MCP_CARDS)
    except Exception as exc:
        logger.warning("MCP panel: status not read | error={}", type(exc).__name__)
        try:
            session.rollback()
        except Exception:
            pass
        return status_view.empty()


def mcp_attention(session: Session) -> int:
    """How many rows of the MCP gateway panel are to look at: the count the
    side navigation shows beside the panel's name on ``/admin``."""
    return int(_mcp_status(session).get("attention") or 0)


@router.get("/mcp", response_class=HTMLResponse)
def mcp_panel(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """The MCP gateway panel. Reads only, and asks no server and no
    Keycloak: the status is what is already known, as on the Status tab.
    Plain ``def``: it reads the database and never awaits."""
    health = _mcp_status(session)
    try:
        servers = _mcp_servers_view(session)
    except Exception as exc:
        logger.warning("MCP panel: registry not read | error={}", type(exc).__name__)
        servers = None
    return templates.TemplateResponse(request, "admin_mcp.html", {
        "title": "MCP gateway",
        "user": admin_user,
        "health": health,
        "mcp_attention": health["attention"],
        "mcp_servers": servers,
    })


def _owner_accounts(session: Session, names: set[str]) -> dict[str, User]:
    if not names:
        return {}
    rows = session.exec(select(User).where(User.username.in_(names))).all()  # type: ignore[attr-defined]
    return {user.username: user for user in rows}


def _new_owners(session: Session, server_id: str, names: list[str]) -> list[str]:
    """The owners the form names, checked: one being added must be a person
    with an account here (a service account has no dashboard). One the entry
    already has is never refused, so an edit cannot fail over somebody who
    left. 400 naming who."""
    found = mcp_servers.get(server_id)
    added = set(names) - set(found.owners if found else ())
    accounts = _owner_accounts(session, added)
    unknown = sorted(added - set(accounts))
    if unknown:
        raise HTTPException(status_code=400, detail=f"No account here: {', '.join(unknown)}. An owner signs in to the dashboard once first.")
    service = sorted(name for name, user in accounts.items() if user.is_service_account)
    if service:
        raise HTTPException(status_code=400, detail=f"Only a person can look after a server: {', '.join(service)}.")
    return names


def _owner_state(user: User | None) -> str:
    return "no account" if user is None else "disabled" if user.is_disabled else ""


def _mcp_servers_view(session: Session) -> dict:
    """The *MCP servers* card: the registry file and its entries, as the
    window's form shows them. Reads the file a worker has in force; asks no server
    and no Keycloak."""
    state = mcp_servers.status()
    servers = mcp_servers.load()
    accounts = _owner_accounts(session, {name for server in servers for name in server.owners})
    return {
        "path": state["path"],
        "exists": state["exists"],
        "error": state["error"],
        "gateway_off": mcp_gateway.unavailable_reason() or "",
        "default_timeout_s": mcp_servers.DEFAULT_TIMEOUT_S,
        "min_timeout_s": mcp_servers.MIN_TIMEOUT_S,
        "max_timeout_s": mcp_servers.MAX_TIMEOUT_S,
        "rows": [
            {
                "id": server.id, "url": server.url, "audience": server.audience, "enabled": server.enabled,
                "title": server.title, "description": server.description,
                "keywords": ", ".join(server.keywords), "roles": ", ".join(server.roles),
                "timeout_s": f"{server.timeout_s:g}",
                "owners": ", ".join(server.owners),
                "owner_rows": [{"name": name, "state": _owner_state(accounts.get(name))} for name in server.owners],
                "custom_timeout": server.timeout_s != mcp_servers.DEFAULT_TIMEOUT_S,
            }
            for server in servers
        ],
    }


def _listed(text: str) -> list[str]:
    """A form field of names separated by commas or lines."""
    return [word.strip() for word in text.replace("\n", ",").split(",") if word.strip()]


def _on_off(value: str, field: str) -> bool:
    if value not in ("on", "off"):
        raise HTTPException(status_code=400, detail=f"{field} must be on or off.")
    return value == "on"


def _mcp_refused(exc: ValueError) -> HTTPException:
    text = str(exc)
    return HTTPException(status_code=400, detail=text[:1].upper() + text[1:] + ("" if text.endswith(".") else "."))


@router.get("/mcp-servers/card", response_class=HTMLResponse)
def mcp_servers_card(request: Request, session: Session = Depends(get_session)):
    """The *MCP servers* card alone: what the page's script puts in place of
    the card after a change. Reads only."""
    return templates.TemplateResponse(request, "_admin_mcp_servers.html", {"mcp": _mcp_servers_view(session)})


@router.post("/mcp-servers")
def save_mcp_server(
    request: Request,
    mode: str = Form("add"),
    id: str = Form(""),
    url: str = Form(""),
    audience: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    keywords: str = Form(""),
    roles: str = Form(""),
    timeout_s: str = Form(""),
    owners: str = Form(""),
    enabled: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Register an MCP server behind the MCP gateway (``mode=add``) or
    change the entry of an id (``mode=edit``), in ``mcp_servers.toml``.
    Validated by the file's own rules (``mcp_servers.entry``); a refused
    entry writes nothing. ``enabled`` (``on`` / ``off``) is required when
    adding; an edit keeps the entry's switch, which has its own route.
    ``owners`` are usernames of people with an account (``_new_owners``).
    Every worker reads the new file at its next look. Plain ``def``: file
    I/O, no await."""
    if mode not in ("add", "edit"):
        raise HTTPException(status_code=400, detail="mode must be add or edit.")
    raw: dict = {"url": url, "audience": audience, "title": title, "description": description}
    if _listed(keywords):
        raw["keywords"] = _listed(keywords)
    if _listed(roles):
        raw["roles"] = _listed(roles)
    if _listed(owners):
        raw["owners"] = _new_owners(session, id.strip(), _listed(owners))
    if timeout_s.strip():
        try:
            raw["timeout_s"] = float(timeout_s)
        except ValueError:
            raise HTTPException(status_code=400, detail="timeout_s must be a number of seconds.")
    if mode == "add":
        raw["enabled"] = _on_off(enabled, "enabled")
    try:
        server = mcp_servers.put(id.strip(), raw, new=mode == "add")
    except ValueError as exc:
        raise _mcp_refused(exc)
    audit.note(mcp_server=server.id, mcp_server_change="added" if mode == "add" else "edited")
    logger.info("MCP server {} | id={} audience={} enabled={} admin={}",
                "registered" if mode == "add" else "changed", server.id, server.audience, server.enabled,
                admin_user.username)
    if wants_json(request):
        return JSONResponse({"ok": True, "id": server.id, "enabled": server.enabled})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/mcp-servers/{server_id}/enabled")
def switch_mcp_server(
    server_id: str,
    request: Request,
    enabled: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Switch a registered MCP server on or off (``enabled=on|off``, never a
    flip). Off: nobody is offered it and it is asked nothing; its entry
    stays, and *Test connection* still tries it."""
    try:
        server = mcp_servers.set_enabled(server_id, _on_off(enabled, "enabled"))
    except ValueError as exc:
        raise _mcp_refused(exc)
    audit.note(mcp_server=server.id, mcp_server_change="switched on" if server.enabled else "switched off")
    logger.info("MCP server switched {} | id={} admin={}", "on" if server.enabled else "off", server.id,
                admin_user.username)
    if wants_json(request):
        return JSONResponse({"ok": True, "id": server.id, "enabled": server.enabled})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/mcp-servers/{server_id}/delete")
def delete_mcp_server(
    server_id: str,
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Take an MCP server out of the registry. Its tools can be found and
    called no more; nothing of the application itself is touched."""
    try:
        left = mcp_servers.remove(server_id)
    except ValueError as exc:
        raise _mcp_refused(exc)
    audit.note(mcp_server=server_id, mcp_server_change="removed")
    logger.info("MCP server removed | id={} left={} admin={}", server_id, len(left), admin_user.username)
    if wants_json(request):
        return JSONResponse({"ok": True, "id": server_id, "servers": len(left)})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/mcp-servers/{server_id}/test")
async def test_mcp_server(
    server_id: str,
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """*Test connection* of one registered MCP server, switched on or not:
    its address (one request without a token), and, when the admin's own
    sign-in holds a role of the application's Keycloak client, the token
    exchange and the server's tool list with the exchanged token
    (``mcp_gateway.try_source``). No tool is called. The address is the
    registry's: a server is tested by its id, never by an address the
    request names. Writes nothing; the reply is the steps."""
    server = mcp_servers.get(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail=f"No server '{server_id[:40]}' is registered.")
    caller, why_not = await run_in_threadpool(mcp_view.signed_in_caller, request.headers.get("authorization"))
    result = await mcp_gateway.try_source(server, caller, why_not)
    audit.note(mcp_server=server.id, mcp_server_test=result["proved"])
    logger.info("MCP server tested | id={} proved={} ok={} admin={}", server.id, result["proved"], result["ok"],
                admin_user.username)
    return JSONResponse(result)


@router.post("/mcp-servers/{server_id}/contract")
async def check_mcp_contract(
    server_id: str,
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """*Check contract* of one registered MCP server, switched on or not:
    point by point, whether it is built as ``docs/mcp-gateway/downstream.md``
    asks (``mcp_contract.check``). Reads only (``initialize``,
    ``tools/list``), no tool is called, and what no read can show is named
    for the admin to ask its team. The address is the registry's."""
    server = mcp_servers.get(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail=f"No server '{server_id[:40]}' is registered.")
    caller, why_not = await run_in_threadpool(mcp_view.signed_in_caller, request.headers.get("authorization"))
    result = await mcp_contract.check(server, caller, why_not)
    audit.note(mcp_server=server.id, mcp_server_contract="ok" if result["ok"] else "failed")
    logger.info("MCP server contract checked | id={} ok={} complete={} admin={}", server.id, result["ok"],
                result["complete"], admin_user.username)
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# Sign-in check: the preflight's checks that need no server
# ---------------------------------------------------------------------------

# More than any access token or Evaluate payload.
_TOKEN_TEXT_MAX = 50_000


def _checked(checks: list) -> dict:
    return {
        "ok": not any(check.status == mcp_preflight.FAIL for check in checks),
        "steps": [{"area": check.area, "title": check.name, "state": check.status, "text": check.detail,
                   **({"fix": check.fix} if check.fix else {})} for check in checks],
    }


@router.post("/mcp-check/setup")
async def check_mcp_setup(admin_user: User = Security(get_web_user, scopes=["admin"])):
    """The *Sign-in check* without a token: the settings, what the realm
    publishes, whether Keycloak takes the gateway's client and secret, the
    Keycloak clients, and ``MCP_PUBLIC_URL`` as a client finds it
    (``mcp_preflight.setup_for_panel``, on a thread of its own). Writes
    nothing. One run at a time a worker: a second is a 409."""
    try:
        checks = await mcp_preflight.setup_for_panel()
    except mcp_preflight.Busy:
        raise HTTPException(status_code=409, detail="The checks are already running. Try again in a minute.")
    return JSONResponse(_checked(checks))


@router.post("/mcp-check/token")
def check_mcp_token(
    token: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """The *Sign-in check* of what an admin pasted: the JSON of Keycloak's
    *Evaluate*, or an access token, judged by the endpoint's own rules
    (``mcp_preflight.check_token``). It is read and forgotten: not stored,
    logged or audited, sent nowhere, and never part of the answer; no
    account is made. Plain ``def``: the realm's keys may be read over HTTP."""
    if not token.strip():
        raise HTTPException(status_code=400, detail="Paste the JSON from Evaluate, or an access token.")
    if len(token) > _TOKEN_TEXT_MAX:
        raise HTTPException(status_code=400, detail="That is too long to be an access token.")
    s = mcp_gateway.settings()
    if not s["issuer"]:
        raise HTTPException(status_code=400, detail="KEYCLOAK_ISSUER_URL is not set: there is no realm to check against.")
    checks, _accepted = mcp_preflight.check_token(token, s, session)
    return JSONResponse(_checked(checks))
