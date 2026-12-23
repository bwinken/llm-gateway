"""Who has the auto mode review's hook, so the dashboard can tell the people
who have not and the admin can see how far the roll-out is.

The gateway cannot see a settings file. What it sees is a hook's first call
(``POST /v1/hooks/tool-review``): from then on the account has it. One row per
account (``tool_review_users``), written once for each of the two things it
says: the hook called (``hook_seen_at``), or the person said they don't use
auto mode (``dismissed_at``). Nothing of the action that was reviewed.

Contract (docs/architecture.md#auto-mode-review-appservicestool_reviewpy):

- An account, never a machine: every machine of a person uses the same key.
  So the notice ends with the first machine, and the script stays in the
  *My API Key* window for the others. A hook that is taken out again is not
  noticed either.
- The notice is for people who use Claude Code (its version was seen in the
  last ``client_rules.VERSION_WINDOW_DAYS`` days), and only while the review
  is ``on``: in ``monitor`` the admin hands out the links.
- Recording never fails the hook's answer.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core import config
from app.core.database import engine
from app.core.logger import logger
from app.models.schema import ClientVersion, ToolReviewUser, User, service_account_clause
from app.services.client_rules import CLIENT, VERSION_WINDOW_DAYS, utcnow

DAYS = VERSION_WINDOW_DAYS

# Accounts whose hook is on record (per worker): a hook calls at every
# command, and the table is asked about an account once.
_known: set[str] = set()


def reset() -> None:
    """Forget whose hook is on record (tests)."""
    _known.clear()


def _stamp(session: Session, username: str, column: str) -> bool:
    """Set ``column`` of the account's row unless it is set. True when this
    call set it."""
    for _ in range(2):
        row = session.get(ToolReviewUser, username) or ToolReviewUser(username=username)
        if getattr(row, column) is not None:
            return False
        setattr(row, column, utcnow())
        session.add(row)
        try:
            session.commit()
            return True
        except IntegrityError:  # another worker added the row first
            session.rollback()
    return False


def _record_hook(username: str) -> None:
    with Session(engine) as session:
        if _stamp(session, username, "hook_seen_at"):
            logger.info("Auto mode review hook seen for the first time | user={}", username)


async def hook_called(username: str) -> None:
    """The account's hook called. Never raises."""
    if username in _known:
        return
    try:
        await run_in_threadpool(_record_hook, username)
    except Exception as exc:  # e.g. before `alembic upgrade`: asked again at the next call
        logger.warning("Auto mode review hook not recorded | user={} error={}: {}", username, type(exc).__name__, exc)
        return
    _known.add(username)


def dismiss(session: Session, username: str) -> None:
    """*I don't use auto mode*: the notice does not come back."""
    _stamp(session, username, "dismissed_at")


def _since(now: datetime | None) -> datetime:
    return (now or utcnow()) - timedelta(days=DAYS)


def notice_due(session: Session, user: User, now: datetime | None = None) -> bool:
    """Whether the dashboard asks this person to add the hook."""
    if config.get_tool_review_settings()["mode"] != "on":
        return False
    if session.get(ToolReviewUser, user.username) is not None:
        return False        # a row says one of the two: it is there, or it is not wanted
    return session.exec(
        select(ClientVersion.id)
        .where(ClientVersion.username == user.username, ClientVersion.client == CLIENT,
               ClientVersion.last_seen_at >= _since(now))
        .limit(1)
    ).first() is not None


def overview(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """The admin card's progress: of the people who used Claude Code in the
    last ``DAYS`` days, how many have the hook, how many said they don't use
    auto mode, and who is left. Enabled accounts of people only: a service
    account has no dashboard to be told on."""
    rows = session.exec(
        select(User.username, ToolReviewUser.hook_seen_at, ToolReviewUser.dismissed_at)
        .outerjoin(ToolReviewUser, ToolReviewUser.username == User.username)
        .where(
            User.username.in_(select(ClientVersion.username).where(
                ClientVersion.client == CLIENT, ClientVersion.last_seen_at >= _since(now),
            )),
            User.is_disabled == False,  # noqa: E712
            ~service_account_clause(),
        )
    ).all()
    installed = sum(1 for _, seen, _ in rows if seen is not None)
    missing = sorted(name for name, seen, dismissed in rows if seen is None and dismissed is None)
    return {
        "days": DAYS, "people": len(rows), "installed": installed,
        "dismissed": len(rows) - installed - len(missing), "missing": missing,
    }
