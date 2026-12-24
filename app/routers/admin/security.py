"""
Admin *Security* tab: the API IP allowlist, Guardrails, the auto mode review
and the audit log.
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
    GUARDRAILS_ACCOUNT_SCOPES,
    GUARDRAILS_BLOCK_MESSAGE_MAX,
    GUARDRAILS_CATEGORY_DESCRIPTION_MAX,
    GUARDRAILS_CATEGORY_USER_MESSAGE_MAX,
    GUARDRAILS_CATEGORY_NAME_RE,
    GUARDRAILS_CATEGORY_RULES,
    GUARDRAILS_ENDPOINTS,
    GUARDRAILS_INPUT_PARTS,
    GUARDRAILS_MAX_CATEGORIES,
    GUARDRAILS_MAX_CHARS_RANGE,
    GUARDRAILS_MAX_IMAGES_RANGE,
    GUARDRAILS_MAX_TOKENS_RANGE,
    GUARDRAILS_MODES,
    GUARDRAILS_ON_FAILURE,
    GUARDRAILS_GROUPS,
    GUARDRAILS_SCOPES,
    GUARDRAILS_STREAM_EVERY_RANGE,
    GUARDRAILS_STREAM_MODES,
    GUARDRAILS_TEXT_MAX,
    GUARDRAILS_TIMEOUT_RANGE_S,
    IP_ALLOWLIST_MODES,
    TOOL_REVIEW_INSTRUCTIONS_MAX,
    TOOL_REVIEW_MODES,
    GuardrailsFileError,
    get_guardrails_settings,
    get_tool_review_settings,
    guardrails_file_problem,
    normalize_guardrails,
    set_guardrails_settings,
    set_ip_allowlist_settings,
    set_tool_review_settings,
    tool_review_models,
)
from app.core.database import get_session
from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ
from app.core.util import wants_json
from app.models.schema import IpAllowRule, User
from app.routers.admin.common import _local_label, router
from app.services import audit, guardrails, ip_allowlist, tool_review, tool_review_hook, tool_review_users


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
    if wants_json(request):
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
    if wants_json(request):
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
    if wants_json(request):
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
    if wants_json(request):
        return JSONResponse({"ok": True, "ended": rule_id})
    return RedirectResponse(url="/admin", status_code=303)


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


# ── Guardrails ──

def _guardrails_view() -> dict:
    """Guardrails settings for the template: never the API key itself. The extra
    request fields are shown as the JSON the admin edits; the instructions
    box is empty while the built-in ones are in use."""
    settings = get_guardrails_settings()
    view = {k: v for k, v in settings.items() if k != "api_key"}
    extra = settings.get("request_extra") or {}
    view["request_extra_json"] = json.dumps(extra, ensure_ascii=False) if extra else ""
    view["instructions_text"] = "" if settings.get("instructions_default") else settings["instructions"]
    # guardrails.toml as it is on disk cannot be read: what is shown is what was read before, or the defaults.
    view["file_problem"] = guardrails_file_problem()
    view["on"] = [scope for scope in GUARDRAILS_SCOPES if settings["active"] and guardrails.judges(settings, scope)]
    view["blocking"] = [scope for scope in view["on"] if settings[scope]["mode"] == "block"]
    # Per group: the scopes it asks the judge in, and those where it can refuse.
    view["group_state"] = {
        group: {
            "on": [scope for scope in view["on"] if group in settings[scope]["groups"]],
            "blocking": [scope for scope in view["on"]
                         if group in settings[scope]["groups"] and settings[group][scope]["mode"] == "block"],
        }
        for group in GUARDRAILS_GROUPS
    }
    return view


def _guardrails_from_form(form) -> dict:
    """Validated ``[guardrails]`` values from the admin card's form. A blank API key
    keeps the stored one (the page never sees it); ``clear_api_key`` removes
    it. Raises 400 on anything invalid, before anything is written."""
    current = get_guardrails_settings()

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
    groups = [str(v).strip().lower() for v in form.getlist("cat_group")]
    descriptions = [str(v) for v in form.getlist("cat_description")]
    # A form that does not carry the field (an older page) keeps what is stored.
    told = [str(v) for v in form.getlist("cat_user_message")] if form.getlist("cat_user_message") else None
    rules = {scope: [str(v).strip().lower() for v in form.getlist(f"cat_rule:{scope}")] for scope in GUARDRAILS_SCOPES}
    categories: dict[str, dict[str, str]] = {}
    for i, name in enumerate(names):
        if not name:
            continue  # an empty row of the editor
        if not GUARDRAILS_CATEGORY_NAME_RE.match(name):
            raise bad(f"category name {name!r}: 2 to 40 characters, a-z, 0-9 and _, starting with a letter.")
        if name in categories:
            raise bad(f"category {name!r} is listed twice.")
        description = descriptions[i].strip() if i < len(descriptions) else ""
        if len(description) > GUARDRAILS_CATEGORY_DESCRIPTION_MAX:
            raise bad(f"category {name!r}: the description is limited to {GUARDRAILS_CATEGORY_DESCRIPTION_MAX} characters.")
        group = groups[i] if i < len(groups) else GUARDRAILS_GROUPS[0]
        if group not in GUARDRAILS_GROUPS:
            raise bad(f"category {name!r}: the group must be one of: {', '.join(GUARDRAILS_GROUPS)}.")
        if told is None:
            user_message = str((current["categories"].get(name) or {}).get("user_message") or "")
        else:
            user_message = " ".join(told[i].split()) if i < len(told) else ""
        if len(user_message) > GUARDRAILS_CATEGORY_USER_MESSAGE_MAX:
            raise bad(f"category {name!r}: what the user is told is limited to {GUARDRAILS_CATEGORY_USER_MESSAGE_MAX} characters.")
        entry = {"group": group, "description": description, "user_message": user_message}
        for scope in GUARDRAILS_SCOPES:
            rule = rules[scope][i] if i < len(rules[scope]) else "ignore"
            if rule not in GUARDRAILS_CATEGORY_RULES:
                raise bad(f"category {name!r}: the rule for {scope} must be one of: {', '.join(GUARDRAILS_CATEGORY_RULES)}.")
            entry[scope] = rule
        categories[name] = entry
    if len(categories) > GUARDRAILS_MAX_CATEGORIES:
        raise bad(f"At most {GUARDRAILS_MAX_CATEGORIES} categories.")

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
        "timeout_s": number("timeout_s", GUARDRAILS_TIMEOUT_RANGE_S, float, "a number of seconds"),
        "max_chars": number("max_chars", GUARDRAILS_MAX_CHARS_RANGE, int, "a whole number"),
        "max_tokens": number("max_tokens", GUARDRAILS_MAX_TOKENS_RANGE, int, "a whole number"),
        "max_images": number("max_images", GUARDRAILS_MAX_IMAGES_RANGE, int, "a whole number", current["max_images"]),
        "request_extra": request_extra,
        "instructions": text("instructions", GUARDRAILS_TEXT_MAX),
        "unavailable_message": text("unavailable_message", GUARDRAILS_BLOCK_MESSAGE_MAX),
        "apply_to": choice("apply_to", GUARDRAILS_ACCOUNT_SCOPES),
        "exempt_users": exempt,
        "endpoints": [e for e in form.getlist("endpoints") if e in GUARDRAILS_ENDPOINTS],
        "categories": categories,
    }
    for group in GUARDRAILS_GROUPS:
        values[group] = {"block_message": text(f"{group}:block_message", GUARDRAILS_BLOCK_MESSAGE_MAX)}
        for scope in GUARDRAILS_SCOPES:
            values[group][scope] = {
                "mode": choice(f"{group}:{scope}:mode", GUARDRAILS_MODES),
                "on_failure": choice(f"{group}:{scope}:on_failure", GUARDRAILS_ON_FAILURE),
                "policy": text(f"{group}:{scope}:policy", GUARDRAILS_TEXT_MAX),
            }
    for scope in GUARDRAILS_SCOPES:
        entry: dict = {}
        if scope.startswith("input"):
            entry["parts"] = [p for p in form.getlist(f"{scope}:parts") if p in GUARDRAILS_INPUT_PARTS]
        else:
            entry["stream"] = choice(f"{scope}:stream", GUARDRAILS_STREAM_MODES)
            entry["stream_every"] = number(
                f"{scope}:stream_every", GUARDRAILS_STREAM_EVERY_RANGE, int, "a whole number",
                current[scope]["stream_every"],
            )
        values[scope] = entry
    turned_on = any(values[g][s]["mode"] != "off" for g in GUARDRAILS_GROUPS for s in GUARDRAILS_SCOPES)
    if values["enabled"] and turned_on and not (base_url and values["model"]):
        raise bad("Set the judge's base URL and model before turning a scope on.")
    return values


def _guardrails_changes(before: dict, after: dict) -> list[str]:
    """What a save changed, for the audit row, from the settings before and
    after as the request path reads them: a switch with its old and new
    value, a text (a policy, the instructions, a message, a category's
    description or what it tells the user) by name only. A policy may itself
    name what is confidential."""
    quoted = ("enabled", "model", "base_url", "vision", "thinking", "structured_output",
              "timeout_s", "max_chars", "max_tokens", "max_images",
              "apply_to", "endpoints", "exempt_users")
    named = ("instructions", "unavailable_message", "request_extra", "api_key")
    out = [f"{key}: {before.get(key)!r} → {after.get(key)!r}" for key in quoted if before.get(key) != after.get(key)]
    out += [key for key in named if before.get(key) != after.get(key)]
    for scope in GUARDRAILS_SCOPES:
        old, new = before[scope], after[scope]
        out += [f"{scope}.{key}: {old.get(key)!r} → {new[key]!r}"
                for key in ("stream", "stream_every", "parts") if key in new and old.get(key) != new[key]]
    for group in GUARDRAILS_GROUPS:
        if before[group]["block_message"] != after[group]["block_message"]:
            out.append(f"{group}.block_message")
        for scope in GUARDRAILS_SCOPES:
            old, new = before[group][scope], after[group][scope]
            out += [f"{group}.{scope}.{key}: {old[key]!r} → {new[key]!r}"
                    for key in ("mode", "on_failure") if old[key] != new[key]]
            if old["policy"] != new["policy"]:
                out.append(f"{group}.{scope}.policy")
    old_cats, new_cats = before["categories"], after["categories"]
    for name in sorted(set(old_cats) | set(new_cats)):
        if name not in new_cats:
            out.append(f"category {name}: removed")
        elif name not in old_cats:
            out.append(f"category {name}: added")
        elif old_cats[name] != new_cats[name]:
            rules = [f"{scope} {old_cats[name][scope]} → {new_cats[name][scope]}" for scope in GUARDRAILS_SCOPES
                     if old_cats[name][scope] != new_cats[name][scope]]
            if old_cats[name]["group"] != new_cats[name]["group"]:
                rules.insert(0, f"group {old_cats[name]['group']} → {new_cats[name]['group']}")
            rules += [label for key, label in (("description", "description"), ("user_message", "user message"))
                      if old_cats[name].get(key) != new_cats[name].get(key)]
            out.append(f"category {name}: " + ", ".join(rules))
    return out


@router.post("/guardrails")
async def update_guardrails(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Save Guardrails' settings to guardrails.toml (admin panel → Guardrails
    card). Takes effect on the next request in every worker: each reads the
    file again when it sees it changed. config.toml is not touched."""
    before = get_guardrails_settings()
    values = _guardrails_from_form(await request.form())
    changes = _guardrails_changes(before, normalize_guardrails(values))
    try:
        set_guardrails_settings(values)
    except GuardrailsFileError as exc:
        # A file someone edited by hand and broke: saving would replace it with what this page shows.
        raise HTTPException(status_code=400, detail=str(exc))
    audit.note(guardrails_changes=changes)
    logger.info(
        "Guardrails settings saved | enabled={} model={} scopes={} changed={} admin={}",
        values["enabled"], values["model"] or "(none)",
        ",".join(
            f"{group}.{scope}={values[group][scope]['mode']}/{values[group][scope]['on_failure']}"
            for group in GUARDRAILS_GROUPS for scope in GUARDRAILS_SCOPES if values[group][scope]["mode"] != "off"
        ) or "all off",
        len(changes), admin_user.username,
    )
    if wants_json(request):
        return JSONResponse({"ok": True, "guardrails": _guardrails_view()})
    return RedirectResponse(url="/admin", status_code=303)


_GUARDRAILS_TEST_TEXT = "Hello! Can you help me write a short poem about the sea?"
_GUARDRAILS_TEST_IMAGE_MAX = 5 * 1024 * 1024
_GUARDRAILS_TEST_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")


async def _guardrails_test_image(form, settings: dict) -> str | None:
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
    if media_type not in _GUARDRAILS_TEST_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="The image must be a PNG, JPEG, WebP or GIF.")
    data = await upload.read(_GUARDRAILS_TEST_IMAGE_MAX + 1)
    if len(data) > _GUARDRAILS_TEST_IMAGE_MAX:
        raise HTTPException(status_code=400, detail="The image is limited to 5 MB.")
    if not data:
        return None
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


@router.post("/guardrails/test")
async def test_guardrails(request: Request):
    """Admin *Test*: judge a sample text, and an image beside it when the
    judge is a VLM, under one scope with the values currently in the form
    (saved or not; enabled or not) and return the verdict with the judge's
    reason, so the judge, a policy and the category rules can be tried before
    they are turned on."""
    form = await request.form()
    values = _guardrails_from_form(form)
    if not values["base_url"] or not values["model"]:
        raise HTTPException(status_code=400, detail="Set the judge's base URL and model first.")
    scope = str(form.get("test_scope") or "").strip().lower()
    if scope not in GUARDRAILS_SCOPES:
        raise HTTPException(status_code=400, detail=f"test_scope must be one of: {', '.join(GUARDRAILS_SCOPES)}.")
    settings = normalize_guardrails(values)  # as the request path would read them
    image = await _guardrails_test_image(form, settings)
    text = str(form.get("test_text") or "").strip() or ("" if image else _GUARDRAILS_TEST_TEXT)
    result = await guardrails.test_judge(settings, scope, text, [image] if image else None)
    result["mode"] = settings[scope]["mode"]
    return JSONResponse(result)


# ── Auto mode review ──

def _tool_review_view(session: Session) -> dict:
    """The *Auto mode review* card: the settings, the models to choose from,
    who has the hook (while the review is not off) and what goes in a user's
    settings.json."""
    settings = get_tool_review_settings()
    users = None
    if settings["mode"] != "off":
        try:
            users = tool_review_users.overview(session)
        except Exception as exc:  # e.g. before `alembic upgrade`
            session.rollback()
            logger.warning("Auto mode review overview failed | error={}: {}", type(exc).__name__, exc)
    return {
        **settings,
        "modes": TOOL_REVIEW_MODES,
        "models": tool_review_models(),
        "default_instructions": tool_review.DEFAULT_INSTRUCTIONS,
        "reply_format": tool_review.REPLY_FORMAT,
        "instructions_max": TOOL_REVIEW_INSTRUCTIONS_MAX,
        "hooks": {fmt: tool_review_hook.snippet(fmt) for fmt in tool_review_hook.FORMATS},
        "users": users,
    }


def _tool_review_form(mode: str, model: str, instructions: str) -> tuple[str, str, str]:
    """The card's values, validated: 400 on anything invalid. Instructions
    that are the built-in ones are stored as none, so that they follow the
    gateway's when those are improved."""
    mode, model = mode.strip().lower(), model.strip()
    instructions = instructions.replace("\r\n", "\n").strip()
    if mode not in TOOL_REVIEW_MODES:
        raise HTTPException(status_code=400, detail=f"mode must be one of: {', '.join(TOOL_REVIEW_MODES)}.")
    if model and model not in tool_review_models():
        raise HTTPException(status_code=400, detail="model must be an on-prem chat model of this gateway.")
    if mode != "off" and not model:
        raise HTTPException(status_code=400, detail="Choose a model before switching the review on.")
    if len(instructions) > TOOL_REVIEW_INSTRUCTIONS_MAX:
        raise HTTPException(status_code=400, detail=f"instructions are limited to {TOOL_REVIEW_INSTRUCTIONS_MAX} characters.")
    if instructions == tool_review.DEFAULT_INSTRUCTIONS:
        instructions = ""
    return mode, model, instructions


@router.post("/tool-review")
def update_tool_review(
    request: Request,
    mode: str = Form(""),
    model: str = Form(""),
    instructions: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Save the auto mode review's settings (``[app].tool_review_*``)."""
    mode, model, instructions = _tool_review_form(mode, model, instructions)
    set_tool_review_settings(mode, model, instructions)
    logger.info(
        "Auto mode review set | mode={} model={} instructions={} admin={}",
        mode, model or "-", "own" if instructions else "built-in", admin_user.username,
    )
    if wants_json(request):
        return JSONResponse({"ok": True, "mode": mode, "model": model})
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/tool-review/test")
async def test_tool_review(
    model: str = Form(""),
    instructions: str = Form(""),
    test_command: str = Form(""),
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Judge one shell command with the values in the form, saved or not.
    Nothing runs it and nothing is recorded."""
    _, model, instructions = _tool_review_form("on", model, instructions)
    if not test_command.strip():
        raise HTTPException(status_code=400, detail="Type a command to try.")
    verdict = await tool_review.judge(
        {"model": model, "instructions": instructions}, "Bash", {"command": test_command}, "/home/user/project",
    )
    return JSONResponse({
        "ok": not verdict.problem, "decision": verdict.decision, "reason": verdict.reason, "by": verdict.by,
        "problem": verdict.problem, "latency_ms": verdict.latency_ms,
    })
