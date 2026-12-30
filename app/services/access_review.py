"""Access review: who may use the gateway, with what, as a workbook a manager can go through.

``GET /admin/api/export/access-review.xlsx`` (the *Access review* button on
the Users tab) downloads it, for every department or for one. It reads and
changes nothing: what a reviewer writes into the *Keep / remove* column is on
paper, and an admin acts on it on the Users tab.

Sheets:
  1. Summary          (one row per department, and how to read the file)
  2. People           (one row per person)
  3. Service accounts (one row per service account, with its owners)

What it does not hold, on purpose:

- **An API key**, not even masked. The file leaves the gateway by mail.
- **Who is an administrator.** That is a role in Keycloak
  (``keycloak.access_of``); the gateway stores no copy, and
  ``users.is_admin`` grants nothing. The Summary sheet says so, or a reader
  would take its absence for "nobody".

Each test it reports is the one the rest of the gateway uses, never a copy:
an unused key is ``unused_keys.is_idle``, an owner to look at is
``stats.owners_to_review``, a department is compared by
``schema.same_department``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from app.core import keycloak
from app.core.timeutil import LOCAL_TZ
from app.models.schema import AppOwner, User, department_of, is_legacy_api_key, same_department
from app.services import unused_keys
from app.services.stats import last_request_column, owners_to_review
from app.services.usage_export import _autosize, _write_header

NO_DEPARTMENT = "(no department)"
_AFFILIATIONS = {
    keycloak.AFFILIATION_PARENT: "Parent company",
    keycloak.AFFILIATION_SUBSIDIARY: "Subsidiary",
}


# ---------------------------------------------------------------------------
# What the report says
# ---------------------------------------------------------------------------

def departments(session: Session) -> list[str]:
    """Every department an account is in, each once however it is written
    (``same_department``), for the choice on the page."""
    found: dict[str, str] = {}
    for code in session.exec(select(User.org_code).distinct().order_by(User.org_code)).all():
        name = (code or "").strip()
        if name:
            found.setdefault(name.casefold(), name)
    return [found[key] for key in sorted(found)]


def _days_since(when: datetime | None, now: datetime) -> int | None:
    return None if when is None else max(0, (now - when).days)


def _common(account: User, now: datetime) -> dict[str, Any]:
    """What a person's row and a service account's have in common."""
    clouds = [name for name, on in (("Azure", account.can_use_azure), ("AWS", account.can_use_bedrock)) if on]
    return {
        "department": department_of(account),
        "username": account.username,
        "active": not account.is_disabled,
        "state": "Disabled" if account.is_disabled else "Active",
        "clouds": clouds,
        "daily_limit_usd": account.daily_limit_usd,
        "cloud_limit_usd": account.cloud_daily_limit_usd,
        "key_issued_at": account.api_key_created_at,
        "key_age_days": _days_since(account.api_key_created_at, now),
        "key_last_used_at": account.api_key_last_used_at,
        "key_unused_days": _days_since(account.api_key_last_used_at, now),
    }


def _key_checks(account: User, now: datetime, n_days: int) -> list[str]:
    checks = []
    if unused_keys.is_idle(account, now, n_days):
        checks.append(f"Key unused for {n_days} days or more")
    if is_legacy_api_key(account.api_key):
        checks.append("Older-format key")
    return checks


def build(session: Session, department: str = "", now: datetime | None = None) -> dict[str, Any]:
    """The review as plain data: ``people`` and ``service_accounts`` (a dict
    per row, by department, then name; accounts without one last), and
    ``departments`` (the counts per department, in the same order).

    ``department`` keeps the accounts of that one only. A disabled account
    is listed (the review is also the record that it is off) but has
    nothing to check: it can do nothing."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    n_days = unused_keys.days()

    owner = aliased(User)
    owned_by: dict[int, list[User]] = {}
    owns: dict[int, list[str]] = {}
    for app_id, app_name, person in session.exec(
        select(User.id, User.username, owner)
        .join(AppOwner, AppOwner.app_id == User.id)  # type: ignore[arg-type]
        .join(owner, owner.id == AppOwner.owner_id)  # type: ignore[arg-type]
        .order_by(User.username, owner.username)
    ).all():
        owned_by.setdefault(int(app_id), []).append(person)
        owns.setdefault(int(person.id), []).append(app_name)
    to_review = {int(entry["id"]): entry["owners"] for entry in owners_to_review(session)}

    accounts = [
        (account, last_request)
        for account, last_request in session.exec(select(User, last_request_column())).all()
        if not department or same_department(account.org_code, department)
    ]
    accounts.sort(key=lambda row: (
        not department_of(row[0]), department_of(row[0]).casefold(), row[0].username.casefold(),
    ))

    people, service_accounts = [], []
    for account, last_request in accounts:
        row = _common(account, now)
        if account.is_service_account:
            checks = _key_checks(account, now, n_days)
            if not owned_by.get(int(account.id)):
                checks.append("No owner")
            for entry in to_review.get(int(account.id), []):
                checks.append(
                    f"Owner {entry['username']} is disabled" if entry["reason"] == "disabled"
                    else f"Owner {entry['username']} is not in this department"
                )
            row.update(
                description=account.description or "",
                owners=[person.username for person in owned_by.get(int(account.id), [])],
                # Service accounts are made without the concurrency limit: one that has it differs.
                other=[] if account.concurrency_waived else ["Concurrency limit applies"],
            )
            service_accounts.append(row)
        else:
            checks = _key_checks(account, now, n_days)
            if account.sso_disabled_at is not None:
                checks.insert(0, "Sign-in disabled at Keycloak, account still active")
            row.update(
                display_name=account.display_name or "",
                company=_AFFILIATIONS.get(account.affiliation, ""),
                owns=owns.get(int(account.id), []),
                last_request_at=last_request,
                other=(
                    (["No concurrency limit"] if account.concurrency_waived else [])
                    + ([] if account.can_overflow_cloud else ["Never moved to the cloud at peak"])
                ),
            )
            people.append(row)
        row["checks"] = checks if row["active"] else []

    return {
        "now": now,
        "department": department.strip(),
        "unused_days": n_days,
        "people": people,
        "service_accounts": service_accounts,
        "departments": _by_department(people, service_accounts),
    }


def _by_department(people: list[dict], service_accounts: list[dict]) -> list[dict[str, Any]]:
    """Counts per department. A permission counts on an active account only."""
    groups: dict[str, dict[str, Any]] = {}
    for kind, rows in (("people", people), ("service_accounts", service_accounts)):
        for row in rows:
            group = groups.setdefault(row["department"].casefold(), {
                "department": row["department"], "people": 0, "service_accounts": 0,
                "disabled": 0, "azure": 0, "aws": 0, "to_check": 0,
            })
            group[kind] += 1
            group["disabled"] += not row["active"]
            group["azure"] += row["active"] and "Azure" in row["clouds"]
            group["aws"] += row["active"] and "AWS" in row["clouds"]
            group["to_check"] += bool(row["checks"])
    return [groups[key] for key in sorted(groups, key=lambda k: (not k, k))]


# ---------------------------------------------------------------------------
# The workbook
# ---------------------------------------------------------------------------

def _put(ws: Worksheet, row: int, column: int, value: Any) -> None:
    """One cell. A text is always a text: names and descriptions are what a
    sign-in or an admin wrote, and openpyxl would make a formula of one that
    starts with ``=`` and refuse the whole file for a control character."""
    cell = ws.cell(row=row, column=column)
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell.data_type = "s"
    elif isinstance(value, datetime):
        cell.value = value.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date()
        cell.number_format = "yyyy-mm-dd"
    else:
        cell.value = value


def _table(ws: Worksheet, first_row: int, headers: list[str], rows: Iterable[list[Any]]) -> None:
    _write_header(ws, first_row, headers)
    last = first_row
    for last, values in enumerate(rows, start=first_row + 1):
        for column, value in enumerate(values, start=1):
            _put(ws, last, column, value)
    if last > first_row:
        ws.auto_filter.ref = f"A{first_row}:{ws.cell(row=last, column=len(headers)).coordinate}"
    ws.freeze_panes = ws.cell(row=first_row + 1, column=1)


def _summary_sheet(ws: Worksheet, report: dict[str, Any], prepared_by: str) -> None:
    ws.title = "Summary"
    _table(ws, 1, [
        "Department", "People", "Service accounts", "Disabled", "Azure access", "AWS access", "To check",
    ], (
        [d["department"] or NO_DEPARTMENT, d["people"], d["service_accounts"], d["disabled"],
         d["azure"], d["aws"], d["to_check"]]
        for d in report["departments"]
    ))
    _autosize(ws)

    made = report["now"].replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
    notes = [
        f"Access review of {report['department'] or 'every department'}, as of "
        f"{made:%Y-%m-%d %H:%M} (Asia/Taipei), prepared by {prepared_by}.",
        "Who is an administrator is not in this file: it is a role in Keycloak. Review that list there.",
        "Azure, AWS and To check count active accounts only; a disabled account can do nothing.",
        "An empty Own cloud limit means the gateway-wide one applies. A limit of 0 is a budget of $0, not no limit.",
        "Key last used is empty when the key has never been used. Last request also counts requests an "
        "application sent for the person, which do not use their key.",
        "Keep / remove and Comment are for the reviewer. The gateway does not read them back: "
        "an admin makes the changes on the Users tab.",
    ]
    start = ws.max_row + 2
    for i, text in enumerate(notes):
        _put(ws, start + i, 1, text)
        ws.cell(row=start + i, column=1).font = Font(italic=True, color="6B7280")


def _people_sheet(ws: Worksheet, report: dict[str, Any]) -> None:
    ws.title = "People"
    _table(ws, 1, [
        "Department", "Account", "Name", "Company", "State", "Cloud access",
        "Daily limit (USD)", "Own cloud limit (USD)", "Other than the default", "Owns service accounts",
        "Key issued", "Key age (days)", "Key last used", "Days since key use", "Last request",
        "To check", "Keep / remove", "Comment",
    ], (
        [r["department"] or NO_DEPARTMENT, r["username"], r["display_name"], r["company"], r["state"],
         " + ".join(r["clouds"]) or "None", r["daily_limit_usd"], r["cloud_limit_usd"], ", ".join(r["other"]),
         ", ".join(r["owns"]), r["key_issued_at"], r["key_age_days"], r["key_last_used_at"],
         r["key_unused_days"], r["last_request_at"], "; ".join(r["checks"]), None, None]
        for r in report["people"]
    ))
    _autosize(ws)


def _service_accounts_sheet(ws: Worksheet, report: dict[str, Any]) -> None:
    ws.title = "Service accounts"
    _table(ws, 1, [
        "Department", "Account", "Description", "Owners", "State", "Cloud access",
        "Daily limit (USD)", "Own cloud limit (USD)", "Other than the default",
        "Key issued", "Key age (days)", "Key last used", "Days since key use",
        "To check", "Keep / remove", "Comment",
    ], (
        [r["department"] or NO_DEPARTMENT, r["username"], r["description"], ", ".join(r["owners"]), r["state"],
         " + ".join(r["clouds"]) or "None", r["daily_limit_usd"], r["cloud_limit_usd"], ", ".join(r["other"]),
         r["key_issued_at"], r["key_age_days"], r["key_last_used_at"], r["key_unused_days"],
         "; ".join(r["checks"]), None, None]
        for r in report["service_accounts"]
    ))
    _autosize(ws)


def workbook(report: dict[str, Any], prepared_by: str) -> bytes:
    """``report`` (``build``) as xlsx bytes, naming who downloaded it."""
    wb = Workbook()
    _summary_sheet(wb.active, report, prepared_by)
    _people_sheet(wb.create_sheet(), report)
    _service_accounts_sheet(wb.create_sheet(), report)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
