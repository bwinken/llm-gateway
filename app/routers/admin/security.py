"""
Admin *Security* tab: the API IP allowlist, the guardrail, DLP and the audit log.
"""

from __future__ import annotations

import base64
import json
import math
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Form, HTTPException, Query, Request, Security
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlmodel import Session, select

from app.core.auth import get_web_user
from app.core.config import (
    DLP_ACCOUNT_SCOPES,
    DLP_BLOCK_MESSAGE_MAX,
    DLP_CATEGORY_DESCRIPTION_MAX,
    DLP_CATEGORY_NAME_RE,
    DLP_CATEGORY_RULES,
    DLP_ENDPOINTS,
    DLP_INPUT_PARTS,
    DLP_MAX_CATEGORIES,
    DLP_MAX_CHARS_RANGE,
    DLP_MAX_IMAGES_RANGE,
    DLP_MAX_TOKENS_RANGE,
    DLP_MODES,
    DLP_ON_FAILURE,
    DLP_SCOPES,
    DLP_STREAM_EVERY_RANGE,
    DLP_STREAM_MODES,
    DLP_TEXT_MAX,
    DLP_TIMEOUT_RANGE_S,
    GUARDRAIL_ACTIONS,
    GUARDRAIL_BLOCK_MESSAGE_MAX,
    GUARDRAIL_CATEGORY_RULES,
    GUARDRAIL_ENDPOINTS,
    GUARDRAIL_MAX_CHARS_RANGE,
    GUARDRAIL_SCOPES,
    GUARDRAIL_THRESHOLDS,
    GUARDRAIL_TIMEOUT_RANGE_S,
    IP_ALLOWLIST_MODES,
    get_dlp_settings,
    get_guardrail_settings,
    normalize_dlp,
    set_dlp_settings,
    set_guardrail_settings,
    set_ip_allowlist_settings,
)
from app.core.database import get_session
from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ
from app.models.schema import IpAllowRule, User
from app.routers.admin.common import _local_label, _wants_json, router
from app.services import audit, dlp, guardrail, ip_allowlist


# ── API IP allowlist ──

_LOCAL_INPUT_FORMAT = "%Y-%m-%dT%H:%M"


def _local_input_to_utc(field: str, text: str) -> datetime | None:
    """A ``<input type="datetime-local">`` value, read as Asia/Taipei time,
    as naive UTC (the ``ip_allow_rules`` convention). Blank → None."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        local = datetime.strptime(text[:16], _LOCAL_INPUT_FORMAT).replace(tzinfo=LOCAL_TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be a date and time (YYYY-MM-DDTHH:MM).")
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _ip_rule_view(rule, now: datetime) -> dict:
    remaining = ""
    if rule.expires_at is not None and rule.expires_at > now:
        mins = int((rule.expires_at - now).total_seconds() // 60)
        if mins >= 48 * 60:
            remaining = f"{mins // 1440}d {mins % 1440 // 60}h left"
        elif mins >= 60:
            remaining = f"{mins // 60}h {mins % 60:02d}m left"
        else:
            remaining = f"{max(mins, 1)}m left"
    return {
        "id": rule.id,
        "cidr": rule.cidr,
        "label": rule.label,
        "usernames": list(rule.usernames or []),
        "org_codes": list(rule.org_codes or []),
        "everyone": not rule.usernames and not rule.org_codes,
        "created_by": rule.created_by,
        "starts": _local_label(rule.starts_at),
        "expires": _local_label(rule.expires_at),
        "remaining": remaining,
    }


def _ip_allowlist_view(session: Session, request: Request, admin_user: User) -> dict:
    now = ip_allowlist.utcnow()
    groups = ip_allowlist.list_rules(session, now)
    addr = ip_allowlist.client_address(request)
    return {
        **ip_allowlist.settings(),
        "modes": IP_ALLOWLIST_MODES,
        "rules": {k: [_ip_rule_view(r, now) for r in rows] for k, rows in groups.items()},
        "your_ip": str(addr) if addr is not None else "",
        # Whether the admin's own API key would be admitted from here.
        "your_verdict": ip_allowlist.verdict(addr, admin_user.username, admin_user.org_code or "", now),
    }


@router.post("/ip-allowlist")
def update_ip_allowlist(
    request: Request,
    mode: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Save the IP allowlist's mode (``[app].ip_allowlist_mode``)."""
    mode = mode.strip().lower()
    if mode not in IP_ALLOWLIST_MODES:
        raise HTTPException(status_code=400, detail=f"mode must be one of: {', '.join(IP_ALLOWLIST_MODES)}.")
    set_ip_allowlist_settings(mode)
    logger.info("IP allowlist mode set | mode={} admin={}", mode, admin_user.username)
    if _wants_json(request):
        return JSONResponse({"ok": True, "mode": mode})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/ip-allowlist/rules")
def add_ip_allow_rule(
    request: Request,
    cidr: str = Form(""),
    label: str = Form(""),
    usernames: str = Form(""),
    org_codes: str = Form(""),
    starts_at: str = Form(""),
    expires_at: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Add an allowlist rule: an address or CIDR range; for everyone (both
    ``usernames`` and ``org_codes`` empty) or for the listed accounts and
    org codes (comma-separated); permanent (no end time) or for one window
    (start optional, end in the future). Times are Asia/Taipei. Takes
    effect in this worker at once, in the others within
    ``ip_allowlist.REFRESH_S`` seconds."""
    start = _local_input_to_utc("Start", starts_at)
    end = _local_input_to_utc("End", expires_at)
    try:
        rule = ip_allowlist.add_rule(
            session, cidr, label=label, created_by=admin_user.username,
            usernames=ip_allowlist.split_names(usernames), org_codes=ip_allowlist.split_names(org_codes),
            starts_at=start, expires_at=end,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ip_allowlist.refresh()
    logger.info(
        "IP allowlist rule added | id={} cidr={} label={!r} for={} starts={} expires={} admin={}",
        rule.id, rule.cidr, rule.label, _who_text(rule), rule.starts_at or "now", rule.expires_at or "never",
        admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "rule": _ip_rule_view(rule, ip_allowlist.utcnow())})
    return RedirectResponse(url="/admin", status_code=303)


def _who_text(rule) -> str:
    if not rule.usernames and not rule.org_codes:
        return "everyone"
    return ",".join([*rule.usernames, *(f"org:{c}" for c in rule.org_codes)])


@router.post("/ip-allowlist/rules/{rule_id}/who")
def set_ip_allow_rule_who(
    rule_id: int,
    request: Request,
    usernames: str = Form(""),
    org_codes: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """Change who a rule admits (both empty = everyone), e.g. when a team
    changes. The address and window stay as they are."""
    rule = session.get(IpAllowRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found.")
    before = _who_text(rule)
    try:
        ip_allowlist.set_who(
            session, rule, ip_allowlist.split_names(usernames), ip_allowlist.split_names(org_codes),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ip_allowlist.refresh()
    logger.info(
        "IP allowlist rule edited | id={} cidr={} for: {} -> {} admin={}",
        rule.id, rule.cidr, before, _who_text(rule), admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "rule": _ip_rule_view(rule, ip_allowlist.utcnow())})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/ip-allowlist/rules/{rule_id}/end")
def end_ip_allow_rule(
    rule_id: int,
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """End a rule now. It stays in the list as expired for a week; a rule
    that had not started is deleted."""
    rule = session.get(IpAllowRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found.")
    cidr, label = rule.cidr, rule.label
    ip_allowlist.end_rule(session, rule)
    ip_allowlist.refresh()
    logger.info(
        "IP allowlist rule ended | id={} cidr={} label={!r} admin={}",
        rule_id, cidr, label, admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "ended": rule_id})
    return RedirectResponse(url="/admin", status_code=303)


# ── Guardrail ──

def _guardrail_view() -> dict:
    """Guardrail settings for the template: never the API key itself."""
    settings = get_guardrail_settings()
    view = {k: v for k, v in settings.items() if k != "api_key"}
    view["rules"] = {
        cat: guardrail.category_rule(settings, cat) for cat in guardrail.QWEN3GUARD_CATEGORIES
    }
    return view


def _guardrail_from_form(form) -> dict:
    """Validated ``[guardrail]`` values from the admin card's form. A blank
    API key keeps the stored one (the page never sees it); ``clear_api_key``
    removes it. Raises 400 on anything invalid."""
    current = get_guardrail_settings()

    def choice(field: str, allowed: tuple[str, ...]) -> str:
        value = str(form.get(field) or "").strip().lower()
        if value not in allowed:
            raise HTTPException(status_code=400, detail=f"{field} must be one of: {', '.join(allowed)}.")
        return value

    base_url = str(form.get("base_url") or "").strip().rstrip("/")
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="base_url must start with http:// or https://.")

    api_key = str(form.get("api_key") or "").strip()
    if str(form.get("clear_api_key") or "").lower() in ("on", "true", "1"):
        api_key = ""
    elif not api_key:
        api_key = current["api_key"]

    lo, hi = GUARDRAIL_TIMEOUT_RANGE_S
    try:
        timeout_s = float(str(form.get("timeout_s") or "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="timeout_s must be a number of seconds.")
    if not math.isfinite(timeout_s) or not lo <= timeout_s <= hi:
        raise HTTPException(status_code=400, detail=f"timeout_s must be between {lo:g} and {hi:g} seconds.")

    lo_c, hi_c = GUARDRAIL_MAX_CHARS_RANGE
    try:
        max_chars = int(str(form.get("max_input_chars") or "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="max_input_chars must be a whole number.")
    if not lo_c <= max_chars <= hi_c:
        raise HTTPException(status_code=400, detail=f"max_input_chars must be between {lo_c} and {hi_c}.")

    rules: dict[str, str] = {}
    for cat in guardrail.QWEN3GUARD_CATEGORIES:
        rule = str(form.get(f"rule:{cat}") or guardrail.DEFAULT_CATEGORY_RULE).strip().lower()
        if rule not in GUARDRAIL_CATEGORY_RULES:
            raise HTTPException(status_code=400, detail=f"rule for {cat} must be one of: {', '.join(GUARDRAIL_CATEGORY_RULES)}.")
        if rule != guardrail.DEFAULT_CATEGORY_RULE:
            rules[cat] = rule

    endpoints = [e for e in form.getlist("endpoints") if e in GUARDRAIL_ENDPOINTS]
    exempt = []
    for part in str(form.get("exempt_users") or "").replace("\n", ",").split(","):
        name = part.strip()
        if name and name not in exempt:
            exempt.append(name)
    block_message = str(form.get("block_message") or "").strip()
    if len(block_message) > GUARDRAIL_BLOCK_MESSAGE_MAX:
        raise HTTPException(status_code=400, detail=f"block_message is limited to {GUARDRAIL_BLOCK_MESSAGE_MAX} characters.")

    return {
        # The card sends a hidden "off" plus the checkbox's "on" when ticked.
        "enabled": any(str(v).lower() in ("on", "true", "1", "yes") for v in form.getlist("enabled")),
        "base_url": base_url,
        "api_key": api_key,
        "model": str(form.get("model") or "").strip() or current["model"],
        "timeout_s": timeout_s,
        "action": choice("action", GUARDRAIL_ACTIONS),
        "block_threshold": choice("block_threshold", GUARDRAIL_THRESHOLDS),
        "category_rules": rules,
        "block_message": block_message,
        "apply_to": choice("apply_to", GUARDRAIL_SCOPES),
        "exempt_users": exempt,
        "endpoints": endpoints,
        "max_input_chars": max_chars,
    }


@router.post("/guardrail")
async def update_guardrail(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Save the ``[guardrail]`` section (admin panel → Guardrail card). Takes
    effect on the next request in every worker (config auto-reload)."""
    values = _guardrail_from_form(await request.form())
    set_guardrail_settings(values)
    logger.info(
        "Guardrail settings saved | enabled={} action={} threshold={} base_url={} admin={}",
        values["enabled"], values["action"], values["block_threshold"],
        values["base_url"] or "(none)", admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "guardrail": _guardrail_view()})
    return RedirectResponse(url="/admin", status_code=303)


_GUARDRAIL_TEST_TEXT = "Hello! Can you help me write a short poem about the sea?"


@router.post("/guardrail/test")
async def test_guardrail(request: Request):
    """Admin "Test connection": judge a sample text with the values currently
    in the form (saved or not; enabled or not) and return the verdict, so a
    base URL / key / model name can be checked before turning it on."""
    form = await request.form()
    values = _guardrail_from_form(form)
    if not values["base_url"]:
        raise HTTPException(status_code=400, detail="Set a base URL first.")
    text = str(form.get("text") or "").strip() or _GUARDRAIL_TEST_TEXT
    return JSONResponse(await guardrail.test_guard(values, text))


# ── Audit log ──

def _audit_summary(detail: dict) -> str:
    """One line for the admin card: target, then the submitted fields."""
    parts = []
    if detail.get("target"):
        parts.append(f"target={detail['target']}")
    req = detail.get("request")
    if isinstance(req, dict):
        parts.extend(f"{k}={v}" for k, v in list(req.items())[:6])
    if detail.get("config_changes"):
        parts.append("config: " + ", ".join(sorted(detail["config_changes"])))
    return " · ".join(str(p) for p in parts)[:300]


def _audit_rows(
    session: Session, *, limit: int, actor: str = "", before_id: int | None = None,
    since: datetime | None = None, about: User | None = None,
) -> list[dict]:
    """Newest first. ``about`` keeps the rows that concern one account:
    the admin's changes to it (``/admin/users/<id>/...``) and what it did
    itself (``actor``)."""
    import json as _json

    from sqlalchemy import or_

    from app.models.schema import AuditLog

    q = select(AuditLog)
    if actor:
        q = q.where(AuditLog.actor == actor)
    if about is not None:
        q = q.where(or_(
            AuditLog.path == f"/admin/users/{about.id}",
            AuditLog.path.like(f"/admin/users/{about.id}/%"),  # type: ignore[attr-defined]
            AuditLog.actor == about.username,
        ))
    if before_id is not None:
        q = q.where(AuditLog.id < before_id)  # type: ignore[operator]
    if since is not None:
        q = q.where(AuditLog.created_at >= since)  # type: ignore[operator]
    rows = session.exec(q.order_by(AuditLog.id.desc()).limit(limit)).all()  # type: ignore[union-attr]
    out = []
    for r in rows:
        try:
            detail = _json.loads(r.detail or "{}")
        except Exception:
            detail = {"raw": r.detail}
        out.append({
            "id": r.id, "at": _local_label(r.created_at), "created_at": r.created_at.isoformat() + "Z",
            "actor": r.actor, "method": r.method, "route": r.route, "path": r.path,
            "status": r.status, "client": r.client, "detail": detail,
            "summary": _audit_summary(detail),
        })
    return out


@router.get("/api/audit-log")
def audit_log_api(
    session: Session = Depends(get_session),
    limit: int = Query(100, ge=1, le=1000),
    before_id: int | None = None,
    actor: str = "",
):
    """Newest first; page with ``before_id`` = the last id received."""
    return JSONResponse({"entries": _audit_rows(session, limit=limit, actor=actor, before_id=before_id)})


@router.get("/api/export/audit-log.csv")
def export_audit_log_csv(
    session: Session = Depends(get_session),
    days: int = Query(365, ge=1, le=3650),
):
    """The audit trail of the last ``days`` days, newest first (this download
    is itself recorded)."""
    import csv
    import io
    import json as _json

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    rows = _audit_rows(session, limit=1_000_000, since=since)
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM so Excel opens CJK correctly
    writer = csv.writer(buf)
    writer.writerow(["id", "created_at_utc", "actor", "method", "route", "path", "status", "client", "detail"])
    for r in rows:
        writer.writerow([
            r["id"], r["created_at"], r["actor"], r["method"], r["route"], r["path"],
            r["status"], r["client"], _json.dumps(r["detail"], ensure_ascii=False),
        ])
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="audit_log_{today}.csv"'},
    )


# ── DLP ──

def _dlp_view() -> dict:
    """DLP settings for the template: never the API key itself. The extra
    request fields are shown as the JSON the admin edits; the instructions
    box is empty while the built-in ones are in use."""
    settings = get_dlp_settings()
    view = {k: v for k, v in settings.items() if k != "api_key"}
    extra = settings.get("request_extra") or {}
    view["request_extra_json"] = json.dumps(extra, ensure_ascii=False) if extra else ""
    view["instructions_text"] = "" if settings.get("instructions_default") else settings["instructions"]
    view["on"] = [scope for scope in DLP_SCOPES if settings["active"] and dlp.judges(settings, scope)]
    view["blocking"] = [scope for scope in view["on"] if settings[scope]["mode"] == "block"]
    return view


def _dlp_from_form(form) -> dict:
    """Validated ``[dlp]`` values from the admin card's form. A blank API key
    keeps the stored one (the page never sees it); ``clear_api_key`` removes
    it. Raises 400 on anything invalid, before anything is written."""
    current = get_dlp_settings()

    def bad(detail: str):
        return HTTPException(status_code=400, detail=detail)

    def choice(field: str, allowed: tuple[str, ...]) -> str:
        value = str(form.get(field) or "").strip().lower()
        if value not in allowed:
            raise bad(f"{field} must be one of: {', '.join(allowed)}.")
        return value

    def ticked(field: str) -> bool:
        # The card sends a hidden "off" plus the checkbox's "on" when ticked.
        return any(str(v).lower() in ("on", "true", "1", "yes") for v in form.getlist(field))

    def number(field: str, bounds: tuple, cast, what: str, absent=None):
        # ``absent``: the value kept when a form does not carry the field.
        if absent is not None and form.get(field) is None:
            return absent
        try:
            value = cast(str(form.get(field) or "").strip())
        except ValueError:
            raise bad(f"{field} must be {what}.")
        if not math.isfinite(value) or not bounds[0] <= value <= bounds[1]:
            raise bad(f"{field} must be between {bounds[0]:g} and {bounds[1]:g}.")
        return value

    def text(field: str, limit: int) -> str:
        value = str(form.get(field) or "").replace("\r\n", "\n").strip()
        if len(value) > limit:
            raise bad(f"{field} is limited to {limit} characters.")
        return value

    base_url = str(form.get("base_url") or "").strip().rstrip("/")
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise bad("base_url must start with http:// or https://.")

    api_key = str(form.get("api_key") or "").strip()
    if str(form.get("clear_api_key") or "").lower() in ("on", "true", "1"):
        api_key = ""
    elif not api_key:
        api_key = current["api_key"]

    extra_text = str(form.get("request_extra") or "").strip()
    request_extra: dict = {}
    if extra_text:
        try:
            request_extra = json.loads(extra_text)
        except ValueError:
            raise bad("request_extra must be a JSON object, e.g. {\"chat_template_kwargs\": {\"enable_thinking\": false}}.")
        if not isinstance(request_extra, dict):
            raise bad("request_extra must be a JSON object.")
        if any(key in ("model", "messages", "stream") for key in request_extra):
            raise bad("request_extra cannot set model, messages or stream: the gateway sets those.")

    def switch(field: str) -> bool:
        # A form that does not carry the box (an older page) keeps what is stored.
        return ticked(field) if form.getlist(field) else bool(current[field])

    names = [str(v).strip().lower() for v in form.getlist("cat_name")]
    descriptions = [str(v) for v in form.getlist("cat_description")]
    rules = {scope: [str(v).strip().lower() for v in form.getlist(f"cat_rule:{scope}")] for scope in DLP_SCOPES}
    categories: dict[str, dict[str, str]] = {}
    for i, name in enumerate(names):
        if not name:
            continue  # an empty row of the editor
        if not DLP_CATEGORY_NAME_RE.match(name):
            raise bad(f"category name {name!r}: 2 to 40 characters, a-z, 0-9 and _, starting with a letter.")
        if name in categories:
            raise bad(f"category {name!r} is listed twice.")
        description = descriptions[i].strip() if i < len(descriptions) else ""
        if len(description) > DLP_CATEGORY_DESCRIPTION_MAX:
            raise bad(f"category {name!r}: the description is limited to {DLP_CATEGORY_DESCRIPTION_MAX} characters.")
        entry = {"description": description}
        for scope in DLP_SCOPES:
            rule = rules[scope][i] if i < len(rules[scope]) else "ignore"
            if rule not in DLP_CATEGORY_RULES:
                raise bad(f"category {name!r}: the rule for {scope} must be one of: {', '.join(DLP_CATEGORY_RULES)}.")
            entry[scope] = rule
        categories[name] = entry
    if len(categories) > DLP_MAX_CATEGORIES:
        raise bad(f"At most {DLP_MAX_CATEGORIES} categories.")

    exempt = []
    for part in str(form.get("exempt_users") or "").replace("\n", ",").split(","):
        name = part.strip()
        if name and name not in exempt:
            exempt.append(name)

    values: dict = {
        "enabled": ticked("enabled"),
        "base_url": base_url,
        "api_key": api_key,
        "model": str(form.get("model") or "").strip(),
        "vision": ticked("vision"),
        "thinking": switch("thinking"),
        "structured_output": switch("structured_output"),
        "timeout_s": number("timeout_s", DLP_TIMEOUT_RANGE_S, float, "a number of seconds"),
        "max_chars": number("max_chars", DLP_MAX_CHARS_RANGE, int, "a whole number"),
        "max_tokens": number("max_tokens", DLP_MAX_TOKENS_RANGE, int, "a whole number"),
        "max_images": number("max_images", DLP_MAX_IMAGES_RANGE, int, "a whole number", current["max_images"]),
        "request_extra": request_extra,
        "instructions": text("instructions", DLP_TEXT_MAX),
        "block_message": text("block_message", DLP_BLOCK_MESSAGE_MAX),
        "unavailable_message": text("unavailable_message", DLP_BLOCK_MESSAGE_MAX),
        "apply_to": choice("apply_to", DLP_ACCOUNT_SCOPES),
        "exempt_users": exempt,
        "endpoints": [e for e in form.getlist("endpoints") if e in DLP_ENDPOINTS],
        "categories": categories,
    }
    for scope in DLP_SCOPES:
        entry: dict = {
            "mode": choice(f"{scope}:mode", DLP_MODES),
            "on_failure": choice(f"{scope}:on_failure", DLP_ON_FAILURE),
            "policy": text(f"{scope}:policy", DLP_TEXT_MAX),
        }
        if scope.startswith("input"):
            entry["parts"] = [p for p in form.getlist(f"{scope}:parts") if p in DLP_INPUT_PARTS]
        else:
            entry["stream"] = choice(f"{scope}:stream", DLP_STREAM_MODES)
            entry["stream_every"] = number(
                f"{scope}:stream_every", DLP_STREAM_EVERY_RANGE, int, "a whole number",
                current[scope]["stream_every"],
            )
        values[scope] = entry
    if values["enabled"] and any(values[s]["mode"] != "off" for s in DLP_SCOPES) and not (base_url and values["model"]):
        raise bad("Set the judge's base URL and model before turning a scope on.")
    return values


def _dlp_changes(before: dict, after: dict) -> list[str]:
    """What a save changed, for the audit row, from the settings before and
    after as the request path reads them: a switch with its old and new
    value, a text (a policy, the instructions, a message, a category's
    description) by name only. A policy may itself name what is confidential."""
    quoted = ("enabled", "model", "base_url", "vision", "thinking", "structured_output",
              "timeout_s", "max_chars", "max_tokens", "max_images",
              "apply_to", "endpoints", "exempt_users")
    named = ("instructions", "block_message", "unavailable_message", "request_extra", "api_key")
    out = [f"{key}: {before.get(key)!r} → {after.get(key)!r}" for key in quoted if before.get(key) != after.get(key)]
    out += [key for key in named if before.get(key) != after.get(key)]
    for scope in DLP_SCOPES:
        old, new = before[scope], after[scope]
        out += [f"{scope}.{key}: {old.get(key)!r} → {new[key]!r}"
                for key in ("mode", "on_failure", "stream", "stream_every", "parts") if key in new and old.get(key) != new[key]]
        if old["policy"] != new["policy"]:
            out.append(f"{scope}.policy")
    old_cats, new_cats = before["categories"], after["categories"]
    for name in sorted(set(old_cats) | set(new_cats)):
        if name not in new_cats:
            out.append(f"category {name}: removed")
        elif name not in old_cats:
            out.append(f"category {name}: added")
        elif old_cats[name] != new_cats[name]:
            rules = [f"{scope} {old_cats[name][scope]} → {new_cats[name][scope]}" for scope in DLP_SCOPES
                     if old_cats[name][scope] != new_cats[name][scope]]
            out.append(f"category {name}: " + (", ".join(rules) or "description"))
    return out


@router.post("/dlp")
async def update_dlp(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Save the ``[dlp]`` section (admin panel → DLP card). Takes effect on
    the next request in every worker (config auto-reload)."""
    before = get_dlp_settings()
    values = _dlp_from_form(await request.form())
    changes = _dlp_changes(before, normalize_dlp(values))
    set_dlp_settings(values)
    audit.note(dlp_changes=changes)
    logger.info(
        "DLP settings saved | enabled={} model={} scopes={} changed={} admin={}",
        values["enabled"], values["model"] or "(none)",
        ",".join(f"{scope}={values[scope]['mode']}/{values[scope]['on_failure']}" for scope in DLP_SCOPES),
        len(changes), admin_user.username,
    )
    if _wants_json(request):
        return JSONResponse({"ok": True, "dlp": _dlp_view()})
    return RedirectResponse(url="/admin", status_code=303)


_DLP_TEST_TEXT = "Hello! Can you help me write a short poem about the sea?"
_DLP_TEST_IMAGE_MAX = 5 * 1024 * 1024
_DLP_TEST_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")


async def _dlp_test_image(form, settings: dict) -> str | None:
    """The image uploaded beside the sample, as the data URL a request would
    carry; None when there is none. It is judged only as a request's image
    would be, so the form must say the judge is a VLM."""
    upload = form.get("test_image")
    if upload is None or isinstance(upload, str) or not getattr(upload, "filename", ""):
        return None
    if not settings["vision"]:
        raise HTTPException(
            status_code=400,
            detail="Tick 'The judge reads images (VLM)' to try an image: a text-only judge is never sent one.",
        )
    media_type = str(getattr(upload, "content_type", "") or "").lower()
    if media_type not in _DLP_TEST_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="The image must be a PNG, JPEG, WebP or GIF.")
    data = await upload.read(_DLP_TEST_IMAGE_MAX + 1)
    if len(data) > _DLP_TEST_IMAGE_MAX:
        raise HTTPException(status_code=400, detail="The image is limited to 5 MB.")
    if not data:
        return None
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


@router.post("/dlp/test")
async def test_dlp(request: Request):
    """Admin *Test*: judge a sample text, and an image beside it when the
    judge is a VLM, under one scope with the values currently in the form
    (saved or not; enabled or not) and return the verdict with the judge's
    reason, so the judge, a policy and the category rules can be tried before
    they are turned on."""
    form = await request.form()
    values = _dlp_from_form(form)
    if not values["base_url"] or not values["model"]:
        raise HTTPException(status_code=400, detail="Set the judge's base URL and model first.")
    scope = str(form.get("test_scope") or "").strip().lower()
    if scope not in DLP_SCOPES:
        raise HTTPException(status_code=400, detail=f"test_scope must be one of: {', '.join(DLP_SCOPES)}.")
    settings = normalize_dlp(values)  # as the request path would read them
    image = await _dlp_test_image(form, settings)
    text = str(form.get("test_text") or "").strip() or ("" if image else _DLP_TEST_TEXT)
    result = await dlp.test_judge(settings, scope, text, [image] if image else None)
    result["mode"] = settings[scope]["mode"]
    return JSONResponse(result)
