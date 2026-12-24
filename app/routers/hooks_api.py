"""
The hooks a client's own program asks the gateway through.

    POST /v1/hooks/tool-review    Claude Code's PreToolUse hook: may this action run without asking?

A hook is called by the program on the user's machine at one point of its
work, with the account's API key, and the answer is in that program's format.
It is neither the model API (nothing is forwarded or billed) nor an account
endpoint (the answer is not about the account), so it is a router of its own,
only with the ``/v1`` prefix, and a 404 while its module is off.

What is decided, and how, is in ``app/services/tool_review.py``.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core import api_docs
from app.core.deps import get_account_user
from app.models.schema import User
from app.services import tool_review, tool_review_users

_MAX_BODY_BYTES = 1024 * 1024

_ERRORS: dict[int | str, dict] = {
    400: {"description": "The body is not a JSON object."},
    401: {"description": "No credential, or one the gateway does not know."},
    403: {"description": "The account is disabled; the address is one the IP allowlist refuses; or the request "
                         "carries `X-On-Behalf-Of`."},
    404: {"description": "The review is not switched on at this site."},
    413: {"description": "The body is larger than 1 MiB."},
    429: {"description": "This address sent too many different invalid API keys and is locked for a while."},
}

router = APIRouter(tags=["hooks"], responses=_ERRORS)


async def _event(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="The body is too large.")
    try:
        event = json.loads(bytes(raw))
    except ValueError:
        event = None
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="The body must be a JSON object.")
    return event


@router.post(
    tool_review.ROUTE, summary="Review an action of Claude Code's auto mode",
    responses=api_docs.answers(api_docs.ToolReview, "The decision, or an empty object: none."),
)
async def review_tool(request: Request, user: User = Depends(get_account_user)) -> JSONResponse:
    """Whether an action Claude Code is about to run in auto mode may run without asking the person, judged by an on-prem model.

    **Sign-in.** API key, as `Authorization: Bearer`. An SSO access token works too.

    **Body.** What Claude Code posts for its `PreToolUse` hook (`type: "http"`), as JSON. Read are
    `hook_event_name`, `permission_mode`, `tool_name`, `tool_input`, `cwd` and `session_id`.

    **Response**

    | Key | Type | Meaning |
    |---|---|---|
    | `hookSpecificOutput` | object | Absent when nothing is decided: Claude Code then goes on as it would without the hook |
    | `hookSpecificOutput.hookEventName` | string | `PreToolUse` |
    | `hookSpecificOutput.permissionDecision` | string | `allow` (it runs), `ask` (the person is asked) or `deny` (it does not run) |
    | `hookSpecificOutput.permissionDecisionReason` | string | Why, in one sentence |

    **Limits and things to know**

    - Decided for `Bash`, `PowerShell` and `WebFetch`, and only while the session is in auto mode.
    - Nothing is decided when the model gives no readable answer within 20 seconds, or the action is
      longer than 16,000 characters: a failure never allows an action.
    - Ordinary work is allowed, a plain `git push` included. A forced push, publishing, deploying,
      wiping a whole folder tree, `sudo`, `ssh` and running what was just downloaded are always `ask`;
      the model is not consulted.
    - The model is not shown the conversation, nor the description the agent gave of its action.
    - It is this gateway's own review, not Claude Code's server-side check. Never billed; it answers
      once the day's budget is spent. The action's text is not logged.
    - Where the site uses Langfuse, each verdict is recorded there: account, session, tool, decision, built-in rule and time. The
      action's text and the reason are included only if the site records prompts too.
    - The account's first call is recorded, by account and time: the dashboard then stops asking the
      person to add the hook.
    - Off unless an admin switched it on; only at this path, with the `/v1` prefix. In the `monitor`
      mode every answer is empty.

    **Errors**

    | Status | When |
    |---|---|
    | 400 | The body is not a JSON object |
    | 404 | The review is not switched on |
    | 413 | The body is larger than 1 MiB |
    """
    if not tool_review.is_on():
        raise HTTPException(status_code=404, detail="Not found.")
    event = await _event(request)
    if event.get("hook_event_name") == tool_review.EVENT:
        await tool_review_users.hook_called(user.username)
    return JSONResponse(await tool_review.review(user.username, event))
