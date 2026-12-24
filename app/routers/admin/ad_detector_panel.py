"""
The admin's **AD detector** page (``GET /admin/ad-detector``): the changes
in the directory as its change detector reported them, in one place. Whether
the webhook is served and what happens to an account (``AD_DETECTOR_MODE``:
``monitor`` or ``enforce``), the module's two status rows as the Status tab
draws them, the last resync with the button that asks for everybody again
(``POST /admin/ad-detector/resync``), the accounts of the people the
directory reports as having left, and who changed and what
(``ad_detector.changes``).

Opening the page reads the module's tables and asks nobody anything. The
button is the one thing here that calls the detector's API, and only when an
admin presses it.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, Security
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlmodel import Session

from app.core.auth import get_web_user
from app.core.database import get_session
from app.core.logger import logger
from app.core.util import wants_json
from app.models.schema import User
from app.routers.admin.common import _local_label, router, templates
from app.routers.admin.users import _STATE_DEFAULTS, _admin_url
from app.services import ad_detector, audit
from app.services import system_status as status_view

PAGE = "/admin/ad-detector"
# The list of changes narrowed (``ad_detector.SHOW``), as the page names each.
_SHOW_LABELS = (
    ("accounts", "People with an account"),
    ("people", "Everybody in the directory"),
    ("all", "Everything taken"),
)


def _part(what: str, session: Session, read, default):
    """One part of the page from its reader. A part that cannot be read
    (before ``alembic upgrade``, say) is left out and said so: it must not
    take the page, and its resync button, down."""
    try:
        return read()
    except Exception as exc:
        logger.warning("AD detector page: {} not read | error={}", what, type(exc).__name__)
        try:
            session.rollback()
        except Exception:
            pass
        return default


def _resync_view(s: dict, reason: str | None) -> dict:
    """Whether a resync can be asked for from here, and what it would do."""
    missing = ad_detector.missing_for_resync(s)
    if reason is not None:
        why_not = f"The webhook is not served ({reason}): what the detector sent would be refused."
    elif missing:
        why_not = "Not set: " + ", ".join(missing) + "."
    else:
        why_not = ""
    return {"can": not why_not, "why_not": why_not, "webhook": s["webhook_name"], "client": s["client_id"]}


def _view(session: Session, show: str) -> dict:
    s = ad_detector.settings()
    reason = ad_detector.unavailable_reason(s)
    status = _part("status", session, lambda: ad_detector.status(session), None)
    rows = status_view.ad_detector_rows(session)
    served = reason is None
    left = _part("accounts", session, lambda: ad_detector.left(session), None) if served else []
    changes = _part("changes", session, lambda: ad_detector.changes(session, show=show), None)
    sync = (status or {}).get("sync")
    return {
        "served": served,
        "reason": reason or "",
        "asked": s["enabled"],
        "mode": s["mode"],
        "mode_invalid": s["mode_invalid"],
        "route": ad_detector.ROUTE,
        "rows": rows,
        "attention": sum(1 for row in rows if row["state"] == status_view.ATTENTION),
        "last_event": _local_label((status or {}).get("last_event_at")),
        "people": (status or {}).get("people", 0),
        "gap": bool(status and status["gap"]),
        "sync": None if not sync else {
            **sync, "started": _local_label(sync["started_at"]), "completed": _local_label(sync["completed_at"]),
        },
        "resync": _resync_view(s, reason),
        "left": None if left is None else [
            {**entry, "marked": _local_label(entry["marked_at"]), "url": _admin_url(_STATE_DEFAULTS, q=entry["username"])}
            for entry in left
        ],
        "changes": None if changes is None else [
            {**entry, "when": _local_label(entry["at"]),
             "url": _admin_url(_STATE_DEFAULTS, q=entry["account"]["username"]) if entry["account"] else ""}
            for entry in changes
        ],
        "show": show,
        "show_labels": _SHOW_LABELS,
        "shown_max": ad_detector.CHANGES_SHOWN,
        "keep_days": ad_detector.KEEP_EVENTS_DAYS,
    }


@router.get("/ad-detector", response_class=HTMLResponse)
def ad_detector_page(
    request: Request,
    show: str = "accounts",
    admin_user: User = Security(get_web_user, scopes=["admin"]),
    session: Session = Depends(get_session),
):
    """The AD detector page. Reads only, and asks neither the detector nor
    Keycloak: every part is the settings or the module's own tables.
    ``show`` narrows the list of changes (``accounts``, ``people``, ``all``;
    anything else is ``accounts``). Plain ``def``: it reads the database and
    never awaits."""
    if show not in ad_detector.SHOW:
        show = "accounts"
    return templates.TemplateResponse(request, "admin_ad_detector.html", {
        "title": "AD detector",
        "user": admin_user,
        "ad": _view(session, show),
    })


@router.post("/ad-detector/resync")
def ask_for_resync(
    request: Request,
    admin_user: User = Security(get_web_user, scopes=["admin"]),
):
    """Ask the detector to send everybody again to this gateway's webhook
    (``ad_detector.resync``, as ``scripts/ad_detector_resync.py`` does). The
    detector then posts everybody in batches and the gateway applies them as
    it applies events, so this has an effect: the page asks the admin first.
    A refusal is its status, never the detector's or Keycloak's own words.
    Plain ``def``: the call blocks, so it runs in the threadpool."""
    s = ad_detector.settings()
    reason = ad_detector.unavailable_reason(s)
    if reason is not None:
        raise HTTPException(status_code=409, detail=f"The webhook is not served ({reason}): what the detector sent "
                                                    "would be refused. Nothing was asked.")
    missing = ad_detector.missing_for_resync(s)
    if missing:
        raise HTTPException(status_code=409, detail="Not set: " + ", ".join(missing) + ". Nothing was asked.")
    try:
        answer = ad_detector.resync(s)
    except ad_detector.DirectoryError as exc:
        audit.note(ad_detector_resync="not done", reason=str(exc))
        logger.warning("AD detector | resync asked for by an admin, not done: {} | admin={}", exc, admin_user.username)
        often = " The detector takes one resync per webhook every ten minutes." if "HTTP 429" in str(exc) else ""
        raise HTTPException(status_code=502, detail=f"Not done: {exc}.{often}")
    sync_id = str(answer.get("sync_id") or "")[:64]
    resources = answer.get("resources") if isinstance(answer.get("resources"), dict) else {}
    people = resources.get("users") if type(resources.get("users")) is int else None
    audit.note(ad_detector_resync="asked", sync_id=sync_id, mode=s["mode"])
    logger.warning("AD detector | resync asked for by an admin | sync_id={} people={} mode={} admin={}",
                   sync_id, people, s["mode"], admin_user.username)
    if wants_json(request):
        return JSONResponse({"ok": True, "sync_id": sync_id, "people": people})
    return RedirectResponse(url=PAGE, status_code=303)
