"""
The webhooks other services post to the gateway.

    POST /v1/webhooks/ad-detector    a change in the directory (AD), from its change detector

A webhook is signed by its sender and takes no API key, no SSO token and no
cookie: the signature over the body, made with a secret the two sides
share, is the whole sign-in. So these routes are in a router of their own,
never in ``v1_api`` or ``account_api`` (where every route authenticates an
account and passes the IP allowlist), and each is a 404 unless its module is
switched on. One path per sender, ``/v1/webhooks/<sender>``, only with the
``/v1`` prefix.

What an event does is in ``app/services/ad_detector.py``; this module reads
the bytes, hands them over and answers.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.core import api_docs
from app.core.logger import logger
from app.services import ad_detector

_ERRORS: dict[int | str, dict] = {
    401: {"description": "The `X-Detector-Signature` header is missing or is not the signature of this body "
                         "(`invalid_signature`). Nothing of the body was read."},
    404: {"description": "The AD detector module is not switched on at this site."},
    413: {"description": "The body is larger than the gateway takes for one event."},
    422: {"description": "The body is signed but is not an event (`validation_error`: not JSON, no `id` or "
                         "`type`, a person without `guid`, `username`, `rev` or `enabled`), or its `version` is "
                         "not one this gateway reads (`unsupported_version`)."},
}

router = APIRouter(tags=["webhooks"], responses=_ERRORS)

# A resync's batch of groups carries their members: large, and still one event.
_MAX_BODY_BYTES = 32 * 1024 * 1024


def _refusal(code: int, name: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": name, "message": message})


async def _note(kind: str) -> None:
    """Count a delivery this route refused itself, for the admin's Status
    tab. Off the event loop when the count is due to be written, which is at
    most once a minute for a kind; it cannot change the answer."""
    due = ad_detector.refusal_due(kind)
    if due:
        await run_in_threadpool(ad_detector.write_refusals, kind, due)


async def _body(request: Request) -> bytes:
    """The bytes as they were sent: the signature is over these, never over
    JSON read and written again. Bounded while it is read."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > _MAX_BODY_BYTES:
        raise _refusal(413, "too_large", "The body is too large for one event.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_BODY_BYTES:
            raise _refusal(413, "too_large", "The body is too large for one event.")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    ad_detector.ROUTE, summary="Take a directory change event",
    responses=api_docs.answers(api_docs.WebhookTaken, "The event was taken, now or at an earlier delivery."),
)
async def ad_detector_event(request: Request) -> JSONResponse:
    """Where the directory's change detector posts each change it finds: a person disabled, deleted, enabled again, moved to another department or renamed.

    **Sign-in.** No API key, no access token, no cookie. The sender signs the body: `X-Detector-Signature`
    is the HMAC-SHA256 of the bytes as sent, with the secret the two sides share, in lower-case hex.

    **Body.** One event of the detector, as JSON: `version` (1), `id`, `type`, `occurred_at`,
    `detected_at`, `source`, and `user` (the person's state after the change, with `guid`, `username`,
    `enabled`, `org_code`, `rev`) and `change`, or for a resend of everything (`sync.*`) `sync_id` and
    the batch.

    **Response**

    | Key | Type | Meaning |
    |---|---|---|
    | `status` | string | `ok`: the event was taken, now or at an earlier delivery |

    **Limits and things to know**

    - An event is taken once, by its `id`: a second delivery is answered `200` and changes nothing.
    - A person's state is taken only when its `rev` is newer than the one kept, so the order events
      arrive in does not matter.
    - A type the gateway does nothing with (groups, roles, a type it does not know yet) is answered
      `200` all the same: only a failure is sent again.
    - What a taken event changes: an account whose person the directory reports disabled or deleted is
      marked for the admin, and disabled where the site set that; a department follows the directory.
      No account is deleted or enabled, and a service account is never touched.
    - Off unless the site switched the module on; then only at this path, with the `/v1` prefix.

    **Errors**

    | Status | When |
    |---|---|
    | 401 | The signature is missing or wrong (`invalid_signature`) |
    | 404 | The module is not switched on |
    | 413 | The body is too large |
    | 422 | Not an event (`validation_error`), or a `version` this gateway does not read (`unsupported_version`) |
    """
    if not ad_detector.is_enabled():
        raise _refusal(404, "not_found", "Not found.")
    signature = request.headers.get("x-detector-signature", "")
    if not ad_detector.well_formed(signature):
        # Before the body is read: what cannot be a signature holds no memory here.
        logger.warning("AD detector | refused: no signature, or not one (64 lower-case hex digits)")
        await _note(ad_detector.NO_SIGNATURE)
        raise _refusal(401, "invalid_signature", "The signature does not match the body.")
    try:
        raw = await _body(request)
    except HTTPException:
        await _note(ad_detector.TOO_LARGE)
        raise
    try:
        # The database is blocking: off the event loop, with the handling's own session.
        code, body = await run_in_threadpool(ad_detector.handle, raw, signature)
    except Exception:
        # The gateway's own failure: a 5xx, so the detector sends it again. Said on the Status tab.
        await _note(ad_detector.FAILED)
        raise
    return JSONResponse(body, status_code=code)
