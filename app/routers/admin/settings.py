"""
Admin *Limits* and *Settings* tabs: the gateway-wide limits (daily, cloud,
concurrency, cloud-budget fallback, cloud overflow), the weekly reports, the
site links, and the MCP servers registered behind the MCP gateway
(``mcp_servers.toml``: its entries and one server's *Test connection*).
"""

from __future__ import annotations

import html as _html

from fastapi import Depends, Form, HTTPException, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlmodel import Session

from app.core import keycloak
from app.core.auth import get_web_user
from app.core.config import (
    CONCURRENCY_MODES,
    OVERFLOW_MODES,
    get_concurrency_cloud_limit,
    get_overflow_settings,
    parse_hhmm,
    set_cloud_budget_fallback,
    set_concurrency_offpeak,
    set_concurrency_settings,
    set_cloud_daily_limit,
    set_default_daily_limit,
    set_overflow_settings,
    set_site_links,
)
from app.core.database import get_session
from app.core.logger import logger
from app.models.schema import ReportSchedule, User
from app.routers.admin.common import _limit_usd, _wants_json, router, templates
from app.services import (
    audit, concurrency, mailer, langfuse_reader, mcp_gateway, mcp_servers, overflow, weekly_reports,
)


@router.post("/default-limit")
async def update_default_limit(
    request: Request,
    session: Session = Depends(get_session),
):
    """Set default daily limit. Bumps any user below the new floor up to it.

    Users with daily_limit_usd = 0 (a deliberate $0 budget) are never modified.
    Users already above the floor are never modified.
    """
    form = await request.form()
    raw_value = form.get("new_default")
    if raw_value is None:
        raise HTTPException(status_code=400, detail="Missing new_default.")
    new_default = _limit_usd(raw_value, "new_default")

    set_default_daily_limit(new_default)

    # Bulk-bump users below the new floor (skip $0 accounts: blocked on purpose).
    from sqlalchemy import update as sql_update
    stmt = (
        sql_update(User)
        .where(User.daily_limit_usd > 0)
        .where(User.daily_limit_usd < new_default)
        .values(daily_limit_usd=new_default)
    )
    result = session.exec(stmt)
    session.commit()
    bumped = result.rowcount or 0
    logger.info("Default daily limit set to ${} — bumped {} users", new_default, bumped)

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/cloud-limit")
async def update_cloud_limit(request: Request):
    """Set the default cloud cap: each user's Azure + Bedrock spend per day,
    for every user with Azure or AWS access and no cap of their own
    (users.cloud_daily_limit_usd). Blank removes the default; 0 is a $0 cap."""
    form = await request.form()
    raw = str(form.get("new_cloud_limit") or "").strip()
    value = None if raw == "" else _limit_usd(raw, "new_cloud_limit")
    set_cloud_daily_limit(value)
    logger.info("Cloud daily limit set to {}", "none" if value is None else f"${value}")
    return RedirectResponse(url="/admin", status_code=303)


# ── Weekly reports ──

def _weekly_reports_view(session: Session) -> dict:
    return {
        "reports": weekly_reports.schedules(session),
        "mail": mailer.status(),
        "langfuse": langfuse_reader.monitoring(),
        "weekdays": weekly_reports.WEEKDAY_NAMES,
        "max_recipients": weekly_reports.MAX_RECIPIENTS,
    }


def _report_or_404(name: str) -> weekly_reports.Report:
    report = weekly_reports.REPORTS.get(name)
    if report is None:
        raise HTTPException(status_code=404, detail="Unknown report.")
    return report


@router.post("/reports/{name}")
def save_report_schedule(
    name: str,
    request: Request,
    enabled: str = Form("off"),
    weekday: str = Form("0"),
    send_time: str = Form(weekly_reports.DEFAULT_TIME),
    recipients: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Save one weekly report's schedule: on / off, the day and time
    (Asia/Taipei) and who gets it. Recipients are usernames or addresses of
    the company domain. A report can only be turned on while Langfuse
    monitoring is on. Saving never sends: when this week's time has already
    passed, the first automatic mail is next week's."""
    report = _report_or_404(name)
    try:
        row = weekly_reports.save_schedule(
            session, report.name, enabled=enabled.strip().lower() == "on",
            weekday=weekly_reports.parse_weekday(weekday), send_time=weekly_reports.parse_time(send_time),
            recipients=weekly_reports.parse_recipients(recipients), updated_by=admin_user.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info(
        "Weekly report schedule saved | report={} enabled={} weekday={} time={} recipients={} admin={}",
        row.name, row.enabled, row.weekday, row.send_time, row.recipients, admin_user.username,
    )
    if _wants_json(request):
        view = next(r for r in weekly_reports.schedules(session) if r["name"] == report.name)
        return JSONResponse({"ok": True, **view})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/reports/{name}/preview", response_class=HTMLResponse)
def preview_report(
    name: str,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """The report about last week as the mail would show it, built now from
    live data (its charts inlined). Nothing is sent."""
    report = _report_or_404(name)
    rendered = weekly_reports.render(session, report.name)
    problems = "".join(f"<li>{_html.escape(problem)}</li>" for problem in rendered.problems)
    banner = (
        '<div style="font-family:Segoe UI,Arial,sans-serif;font-size:13px;background:#f4f3ef;color:#52514e;'
        'padding:10px 14px;margin-bottom:18px">'
        f"<b>Preview.</b> Subject: {_html.escape(rendered.subject)}"
        + (f'<ul style="margin:6px 0 0 18px;padding:0;color:#d03b3b">{problems}</ul>' if problems else "")
        + "</div>"
    )
    return HTMLResponse(
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{_html.escape(report.title)} preview</title></head>"
        f'<body style="background:#ffffff;margin:24px">{banner}{weekly_reports.preview_html(rendered)}</body></html>'
    )


@router.post("/reports/{name}/send")
def send_report_now(
    name: str,
    to: str = Form("me"),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Send the report about last week now: to the admin's own mailbox
    (``to=me``, marked [TEST]) or to the report's saved recipients
    (``to=recipients``). The schedule is left as it is."""
    report = _report_or_404(name)
    if not mailer.is_enabled():
        raise HTTPException(status_code=400, detail="Mail is not configured (see .env).")
    monitoring = langfuse_reader.monitoring()
    if not monitoring["on"]:
        raise HTTPException(status_code=400, detail=f"{monitoring['reason']} Nothing is sent until it is on.")
    to = to.strip().lower()
    if to == "recipients":
        addresses = weekly_reports.recipients_of(session.get(ReportSchedule, report.name))
        if not addresses:
            raise HTTPException(status_code=400, detail="This report has no saved recipients.")
        kind, prefix = "requested", ""
    else:
        addresses = [mailer.address_for(admin_user.username)]
        if not mailer.in_company_domain(addresses[0]):
            raise HTTPException(status_code=400, detail=f"Mail goes to @{mailer.settings()['domain']} addresses only.")
        kind, prefix = "test", "[TEST] "
    ok, detail, _rendered = weekly_reports.send(
        session, report.name, addresses, kind=kind, actor=admin_user.username, subject_prefix=prefix,
    )
    audit.note(report=report.name, report_to=", ".join(addresses), report_ok=ok)
    return JSONResponse({"ok": ok, "to": addresses, "detail": detail})


@router.post("/site-links")
async def update_site_links(request: Request):
    """Set the web-UI site links (support bot / install guide).

    Both URLs are stored in config.toml [app]. An empty value hides the
    corresponding UI element (floating support-bot button / navbar
    "Install Guide" link). Only http(s) or site-relative URLs are accepted
    so an admin typo can never inject a javascript: link into every page.
    """
    form = await request.form()

    def _clean_url(field: str) -> str:
        value = str(form.get(field) or "").strip()
        if value and not value.lower().startswith(("http://", "https://", "/")):
            raise HTTPException(
                status_code=400,
                detail=f"{field} must start with http://, https:// or /.",
            )
        return value

    support_bot_url = _clean_url("support_bot_url")
    install_guide_url = _clean_url("install_guide_url")
    set_site_links(support_bot_url=support_bot_url, install_guide_url=install_guide_url)
    logger.info(
        "Site links updated | support_bot_url={} install_guide_url={}",
        support_bot_url or "(hidden)", install_guide_url or "(hidden)",
    )

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/cloud-budget-fallback")
async def update_cloud_budget_fallback(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Enable/disable the cloud-budget fallback (``[app].cloud_budget_fallback``).

    When on, a ``/v1/*`` request for an Azure/Bedrock alias whose daily
    cloud cap is exhausted is served by the on-prem vLLM default
    instead of being refused with 429. The overall ``daily_limit_usd`` is
    unaffected — once that is gone the request is refused as before.

    Form field ``enabled``: ``on`` / ``true`` / ``1`` → enabled; anything
    else (including the field being absent, as an unchecked checkbox is) →
    disabled. Returns JSON when the client asks for it (the admin page
    toggles in place); otherwise redirects back to ``/admin``.
    """
    form = await request.form()
    raw = str(form.get("enabled") or "").strip().lower()
    enabled = raw in ("on", "true", "1", "yes")
    set_cloud_budget_fallback(enabled)
    logger.info(
        "Cloud budget fallback {} | admin={}",
        "enabled" if enabled else "disabled", admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "cloud_budget_fallback": enabled})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/concurrency-limit")
async def update_concurrency_limit(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Set the per-user concurrency limit (``[app].concurrency_limit_mode`` /
    ``concurrency_limit`` / ``concurrency_cloud_limit``).

    Form fields: ``mode`` — ``off`` / ``monitor`` / ``enforce``; ``limit`` — an
    integer >= 1 (required in every mode, so switching back on later doesn't
    silently come up with a stale or missing number), for local requests;
    ``cloud_limit`` — the same for Azure / Bedrock requests, counted apart
    (optional: left out, the stored value stays). "Unlimited" is
    ``mode=off``, never a magic limit value. Takes effect on the next request
    in every worker (config auto-reload); nothing in flight is interrupted.
    """
    form = await request.form()
    mode = str(form.get("mode") or "").strip().lower()
    if mode not in CONCURRENCY_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"mode must be one of: {', '.join(CONCURRENCY_MODES)}.",
        )
    raw_limit = str(form.get("limit") or "").strip()
    try:
        limit = int(raw_limit)
    except ValueError:
        raise HTTPException(status_code=400, detail="limit must be a whole number.")
    if limit < 1:
        raise HTTPException(
            status_code=400,
            detail="limit must be at least 1 (use mode 'off' for no limit).",
        )
    raw_cloud = str(form.get("cloud_limit") or "").strip()
    if raw_cloud:
        try:
            cloud_limit = int(raw_cloud)
        except ValueError:
            raise HTTPException(status_code=400, detail="cloud_limit must be a whole number.")
        if cloud_limit < 1:
            raise HTTPException(
                status_code=400,
                detail="cloud_limit must be at least 1 (use mode 'off' for no limit).",
            )
        set_concurrency_settings(mode, limit, cloud_limit=cloud_limit)
    else:
        cloud_limit = get_concurrency_cloud_limit()
        set_concurrency_settings(mode, limit)
    logger.info(
        "Concurrency limit set | mode={} limit={} cloud_limit={} admin={}",
        mode, limit, cloud_limit, admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "mode": mode, "limit": limit, "cloud_limit": cloud_limit})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/concurrency-offpeak")
async def update_concurrency_offpeak(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Set the off-peak hours (``[app].concurrency_offpeak_start`` / ``_end``
    / ``_weekends``), during which local requests are not held to the local
    concurrency limit (cloud requests keep theirs).

    Form fields: ``start`` / ``end`` — Asia/Taipei ``HH:MM``, both or neither
    (both empty = no daily window; a window may cross midnight, end is
    exclusive; start == end is refused, it would be ambiguous);
    ``weekends`` — ``on`` makes all of Saturday and Sunday off-peak (any
    other value or absent = off). Takes effect on the next request.
    """
    form = await request.form()
    raw_start = str(form.get("start") or "").strip()
    raw_end = str(form.get("end") or "").strip()
    weekends = str(form.get("weekends") or "").strip().lower() in ("on", "true", "1", "yes")
    if bool(raw_start) != bool(raw_end):
        raise HTTPException(
            status_code=400,
            detail="Set both the start and the end of the off-peak hours, or neither.",
        )
    start = end = ""
    if raw_start:
        start, end = parse_hhmm(raw_start), parse_hhmm(raw_end)
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="Off-peak times must be HH:MM (00:00–23:59).")
        if start == end:
            raise HTTPException(
                status_code=400,
                detail="Off-peak start and end must differ (leave both empty for no daily window).",
            )
    set_concurrency_offpeak(start, end, weekends)
    logger.info(
        "Concurrency off-peak hours set | start={} end={} weekends={} admin={}",
        start or "-", end or "-", weekends, admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({
            "ok": True, "start": start, "end": end, "weekends": weekends,
            "active": concurrency.is_offpeak(),
        })
    return RedirectResponse(url="/admin", status_code=303)


# ── Cloud overflow ──

# Form field -> what an admin reads in a refusal.
_OVERFLOW_FIELDS: dict[str, str] = {
    "waiting_high": "Move accounts at",
    "waiting_low": "Move back at",
    "consecutive": "Readings in a row",
    "grab_max": "Moved per round",
    "release_per_round": "Moved back per round",
    "min_stay_min": "Minimum stay",
    "idle_min": "Idle after",
    "budget_stop_pct": "Stop moving at",
}


@router.post("/overflow")
async def update_overflow(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Save peak overflow's settings (``[app].overflow_*``; see
    ``app/services/overflow.py``).

    Form fields: ``mode`` (``off`` / ``monitor`` / ``enforce``), the whole
    numbers of ``_OVERFLOW_FIELDS`` and ``daily_budget_usd`` (>= 0; $0 means
    nothing overflows). A field left out keeps its stored value; the lower
    threshold must be below the upper one. Which model overflows to which
    cloud model is per model, in Admin -> Models. Switching the mode off
    moves everyone back at once.
    """
    form = await request.form()
    values = dict(get_overflow_settings())
    mode = str(form.get("mode") or values["mode"]).strip().lower()
    if mode not in OVERFLOW_MODES:
        raise HTTPException(status_code=400, detail=f"mode must be one of: {', '.join(OVERFLOW_MODES)}.")
    values["mode"] = mode
    for name, label in _OVERFLOW_FIELDS.items():
        raw = str(form.get(name) or "").strip()
        if not raw:
            continue
        try:
            values[name] = int(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{label} must be a whole number.")
    if form.get("daily_budget_usd") not in (None, ""):
        values["daily_budget_usd"] = _limit_usd(form.get("daily_budget_usd"), "daily_budget_usd")
    try:
        set_overflow_settings(values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info(
        "Cloud overflow settings saved | {} admin={}",
        " ".join(f"{k}={v}" for k, v in values.items()), admin_user.username,
    )
    if mode == "off":
        moved_back = overflow.release_all(session, "overflow switched off")
        if moved_back:
            logger.info("Cloud overflow switched off: {} account(s) moved back on-prem", moved_back)
    overflow.refresh()
    if _wants_json(request):
        return JSONResponse({"ok": True, **values})
    return RedirectResponse(url="/admin", status_code=303)


# ── MCP servers (app/services/mcp_servers.py): the registry behind the MCP gateway ──

def _mcp_servers_view() -> dict:
    """The *MCP servers* card: the registry file and its entries, as the
    form shows them. Reads the file a worker has in force; asks no server
    and no Keycloak."""
    state = mcp_servers.status()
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
                "custom_timeout": server.timeout_s != mcp_servers.DEFAULT_TIMEOUT_S,
            }
            for server in mcp_servers.load()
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
def mcp_servers_card(request: Request):
    """The *MCP servers* card alone: what the page's script puts in place of
    the card after a change. Reads only."""
    return templates.TemplateResponse(request, "_admin_mcp_servers.html", {"mcp": _mcp_servers_view()})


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
    enabled: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Register an MCP server behind the MCP gateway (``mode=add``) or
    change the entry of an id (``mode=edit``), in ``mcp_servers.toml``.
    Validated by the file's own rules (``mcp_servers.entry``); a refused
    entry writes nothing. ``enabled`` (``on`` / ``off``) is required when
    adding; an edit keeps the entry's switch, which has its own route.
    Every worker reads the new file at its next look. Plain ``def``: file
    I/O, no await."""
    if mode not in ("add", "edit"):
        raise HTTPException(status_code=400, detail="mode must be add or edit.")
    raw: dict = {"url": url, "audience": audience, "title": title, "description": description}
    if _listed(keywords):
        raw["keywords"] = _listed(keywords)
    if _listed(roles):
        raw["roles"] = _listed(roles)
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
    if _wants_json(request):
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
    if _wants_json(request):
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
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": server_id, "servers": len(left)})
    return RedirectResponse(url="/admin", status_code=303)


def _admin_caller(request: Request) -> tuple[mcp_gateway.Caller | None, str]:
    """The admin who pressed *Test connection*, as the MCP gateway would see
    them: their own sign-in's token, read by the endpoint's own check
    (``keycloak.decode_for``). None with the reason where there is no such
    token (the MCP gateway is not served, sign-in is not Keycloak). Blocking
    (the realm's keys may be read over HTTP): called in the threadpool."""
    s = mcp_gateway.settings()
    reason = mcp_gateway.unavailable_reason(s)
    if reason is not None:
        return None, f"The MCP gateway is not served here ({reason}), so only the address was asked."
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    token = token.strip()
    payload = keycloak.decode_for(token, s["client_id"]) if scheme.lower() == "bearer" and token else None
    if payload is None:
        return None, "Your sign-in's token could not be read as one of the gateway's client, so only the address was asked."
    return mcp_gateway.caller_from(payload, token), ""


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
    caller, why_not = await run_in_threadpool(_admin_caller, request)
    result = await mcp_gateway.try_source(server, caller, why_not)
    audit.note(mcp_server=server.id, mcp_server_test=result["proved"])
    logger.info("MCP server tested | id={} proved={} ok={} admin={}", server.id, result["proved"], result["ok"],
                admin_user.username)
    return JSONResponse(result)
