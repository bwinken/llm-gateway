"""The access review: who may use the gateway, with what, as a workbook for a
manager (``app/services/access_review.py``, ``GET /admin/api/export/access-review.xlsx``)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlmodel import select

from app.models.schema import AppOwner, AuditLog, UsageLog, User
from tests.conftest import web_auth_header

NOW = datetime(2026, 12, 30, 4, 0)
URL = "/admin/api/export/access-review.xlsx"


def _user(name: str, **fields) -> User:
    fields.setdefault("api_key_created_at", NOW - timedelta(days=100))
    fields.setdefault("api_key_last_used_at", NOW - timedelta(days=1))
    return User(username=name, **fields)


@pytest.fixture()
def accounts(db_session):
    rows = {u.username: u for u in (
        _user("alice", display_name="Alice Wu", org_code="ENG", affiliation="parent", can_use_azure=True,
              can_use_bedrock=True, cloud_daily_limit_usd=5.0, concurrency_waived=True, can_overflow_cloud=False),
        _user("bob", org_code=" eng ", api_key_last_used_at=NOW - timedelta(days=120)),
        _user("carol", org_code="RAD", api_key="sk-internal-1700000000-abcdef12", sso_disabled_at=NOW),
        _user("dave", org_code="RAD", is_disabled=True, can_use_azure=True, api_key_last_used_at=None),
        _user("erin"),
        _user("nightly", org_code="ENG", is_service_account=True, concurrency_waived=True, description="Nightly job"),
        _user("orphan", org_code="RAD", is_service_account=True),
    )}
    db_session.add_all(rows.values())
    db_session.commit()
    for name in ("alice", "carol", "dave"):
        db_session.add(AppOwner(app_id=rows["nightly"].id, owner_id=rows[name].id))
    db_session.commit()
    return rows


def _build(db_session, department: str = ""):
    from app.services import access_review

    report = access_review.build(db_session, department, now=NOW)
    return report, {r["username"]: r for r in (*report["people"], *report["service_accounts"])}


class TestWhatItSays:
    def test_a_persons_permissions_and_key(self, db_session, accounts):
        _, rows = _build(db_session)
        alice = rows["alice"]
        assert alice["clouds"] == ["Azure", "AWS"] and alice["company"] == "Parent company"
        assert alice["cloud_limit_usd"] == 5.0 and alice["daily_limit_usd"] == 10.0
        assert alice["other"] == ["No concurrency limit", "Never moved to the cloud at peak"]
        assert alice["owns"] == ["nightly"]
        assert (alice["key_age_days"], alice["key_unused_days"]) == (100, 1)
        assert alice["checks"] == []

    def test_what_a_reviewer_should_check(self, db_session, accounts):
        _, rows = _build(db_session)
        assert rows["bob"]["checks"] == ["Key unused for 90 days or more"]
        assert rows["carol"]["checks"] == ["Sign-in disabled at Keycloak, account still active", "Older-format key"]
        assert rows["orphan"]["checks"] == ["No owner"]
        assert rows["orphan"]["other"] == ["Concurrency limit applies"]

    def test_a_disabled_account_is_listed_with_nothing_to_check(self, db_session, accounts):
        report, rows = _build(db_session)
        assert rows["dave"]["state"] == "Disabled" and rows["dave"]["checks"] == []
        rad = next(d for d in report["departments"] if d["department"] == "RAD")
        # Its Azure flag opens nothing, so it is not counted as access.
        assert (rad["people"], rad["disabled"], rad["azure"]) == (2, 1, 0)

    def test_owners_are_judged_as_the_admin_page_judges_them(self, db_session, accounts):
        from app.services.stats import owners_to_review

        _, rows = _build(db_session)
        assert rows["nightly"]["owners"] == ["alice", "carol", "dave"]
        assert rows["nightly"]["checks"] == [
            "Owner carol is not in this department", "Owner dave is not in this department",
        ]
        [entry] = owners_to_review(db_session)
        assert [o["username"] for o in entry["owners"]] == ["carol", "dave"]

    def test_unused_is_the_unused_key_jobs_own_number(self, db_session, accounts, monkeypatch):
        monkeypatch.setenv("UNUSED_KEY_DAYS", "150")
        report, rows = _build(db_session)
        assert report["unused_days"] == 150 and rows["bob"]["checks"] == []

    def test_last_request_counts_what_an_application_sent_for_the_person(self, db_session, accounts):
        when = datetime(2026, 12, 29, 3, 0)
        db_session.add(UsageLog(user_id=accounts["bob"].id, via_user_id=accounts["nightly"].id, created_at=when))
        db_session.commit()
        _, rows = _build(db_session)
        assert rows["bob"]["last_request_at"].replace(tzinfo=None) == when
        assert rows["bob"]["checks"], "the key itself is still unused"


class TestDepartments:
    def test_one_department_however_it_is_written(self, db_session, accounts):
        from app.services import access_review

        assert [name.upper() for name in access_review.departments(db_session)] == ["ENG", "RAD"]
        report, rows = _build(db_session, "eng")
        assert set(rows) == {"alice", "bob", "nightly"}
        assert len(report["departments"]) == 1

    def test_accounts_without_one_come_last(self, db_session, accounts):
        report, _ = _build(db_session)
        assert [d["department"].upper() for d in report["departments"]] == ["ENG", "RAD", ""]
        assert report["people"][-1]["username"] == "erin"
        assert sum(d["people"] for d in report["departments"]) == len(report["people"])


class TestTheFile:
    def _get(self, client, admin_user, **params):
        return client.get(URL, params=params, headers=web_auth_header(sub=admin_user.username, scopes=["admin"]))

    def test_sheets_and_who_prepared_it(self, client, admin_user, accounts):
        resp = self._get(client, admin_user)
        assert resp.status_code == 200
        assert 'filename="access_review_2' in resp.headers["content-disposition"]
        wb = load_workbook(BytesIO(resp.content))
        assert wb.sheetnames == ["Summary", "People", "Service accounts"]
        summary = "\n".join(str(row[0]) for row in wb["Summary"].iter_rows(values_only=True))
        assert f"prepared by {admin_user.username}" in summary
        assert "Who is an administrator is not in this file" in summary and "(no department)" in summary
        header, *rows = wb["People"].iter_rows(values_only=True)
        alice = dict(zip(header, next(r for r in rows if r[1] == "alice")))
        assert alice["Cloud access"] == "Azure + AWS" and alice["Keep / remove"] is None

    def test_no_api_key_is_in_it(self, client, admin_user, accounts):
        from app.models.schema import mask_api_key

        wb = load_workbook(BytesIO(self._get(client, admin_user).content))
        text = "\n".join(str(v) for ws in wb for row in ws.iter_rows(values_only=True) for v in row if v is not None)
        assert "alice" in text and "sk-" not in text
        for account in accounts.values():
            assert account.api_key not in text and mask_api_key(account.api_key) not in text

    def test_a_name_is_never_a_formula_and_never_breaks_the_file(self, client, db_session, admin_user, accounts):
        db_session.add(_user("mallory", display_name='=HYPERLINK("http://evil.example","x")', org_code="ENG"))
        db_session.add(_user("ctrl", display_name="a\x07b", org_code="ENG"))
        db_session.commit()
        wb = load_workbook(BytesIO(self._get(client, admin_user).content))
        cells = {row[1].value: row[2] for row in wb["People"].iter_rows(min_row=2)}
        assert cells["mallory"].data_type == "s" and cells["mallory"].value.startswith("=HYPERLINK")
        assert cells["ctrl"].value == "ab"

    def test_dates_are_asia_taipei(self, client, db_session, admin_user):
        db_session.add(_user("late", api_key_created_at=datetime(2026, 5, 1, 20, 0)))
        db_session.commit()
        wb = load_workbook(BytesIO(self._get(client, admin_user).content))
        header, *rows = wb["People"].iter_rows(values_only=True)
        late = dict(zip(header, next(r for r in rows if r[1] == "late")))
        assert late["Key issued"].strftime("%Y-%m-%d") == "2026-05-02"

    def test_one_department_only(self, client, admin_user, accounts):
        resp = self._get(client, admin_user, department="RAD")
        assert "access_review_RAD_" in resp.headers["content-disposition"]
        wb = load_workbook(BytesIO(resp.content))
        names = {r[1] for ws in (wb["People"], wb["Service accounts"]) for r in ws.iter_rows(min_row=2, values_only=True)}
        assert names == {"carol", "dave", "orphan"}

    def test_a_department_written_in_chinese(self, client, db_session, admin_user):
        db_session.add(_user("wang", org_code="研發"))
        db_session.commit()
        resp = self._get(client, admin_user, department="研發")
        assert resp.status_code == 200 and "access_review_2" in resp.headers["content-disposition"]

    def test_an_unknown_department_is_refused_not_empty(self, client, admin_user, accounts):
        assert self._get(client, admin_user, department="NOPE").status_code == 404

    def test_admins_only(self, client, db_session, accounts):
        resp = client.get(URL, headers=web_auth_header(sub="alice", scopes=["read"]))
        assert resp.status_code == 403

    def test_the_download_is_audited_and_changes_nothing(self, client, db_session, admin_user, accounts):
        before = {u.username: u.model_dump() for u in db_session.exec(select(User)).all()}
        self._get(client, admin_user, department="ENG")
        db_session.expire_all()
        assert {u.username: u.model_dump() for u in db_session.exec(select(User)).all()} == before
        [entry] = db_session.exec(select(AuditLog)).all()
        detail = json.loads(entry.detail)
        assert entry.route == URL and entry.actor == admin_user.username
        assert (detail["department"], detail["people"], detail["service_accounts"]) == ("ENG", 2, 1)

    def test_the_users_tab_offers_it(self, client, admin_user, accounts):
        page = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        form = page.split('id="accessReview"')[1].split("</form>")[0]
        assert URL in form and '<option value="RAD">RAD</option>' in form
