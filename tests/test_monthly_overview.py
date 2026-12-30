"""The admin page's month view (``stats.get_monthly_overview``): one aggregate
over usage_logs feeding the totals, both leaderboards, the per-user columns
and the department table. Also pins what a service account is: the
``users.is_service_account`` column, whatever the account is named."""

from __future__ import annotations

import inspect
from datetime import datetime, timezone
from decimal import Decimal

from sqlmodel import select

from app.models.schema import User, UsageLog, service_account_clause
from app.services.stats import get_monthly_overview


def _user(session, username: str, org: str = "", service: bool = False) -> User:
    u = User(username=username, org_code=org, is_service_account=service)
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


def _spend(session, user: User, usd: str, *, inp: int = 100, out: int = 10) -> None:
    session.add(UsageLog(
        user_id=user.id, model="m", model_type="llm", input_tokens=inp,
        output_tokens=out, cost_usd=Decimal(usd), endpoint="/v1/messages",
        created_at=datetime.now(timezone.utc),  # always inside this month
    ))
    session.commit()


class TestServiceAccountClause:
    def test_the_column_decides_not_the_name(self, db_session):
        # A service account can be named anything; a name of the old app_
        # form is not one unless the column says so.
        for name in ("app_batch", "billing-bot"):
            _user(db_session, name, service=True)
        for name in ("app_person", "apple", "app1"):
            _user(db_session, name)
        service = db_session.exec(select(User.username).where(service_account_clause())).all()
        assert sorted(service) == ["app_batch", "billing-bot"]
        people = db_session.exec(select(User.username).where(~service_account_clause())).all()
        assert sorted(people) == ["app1", "app_person", "apple"]


class TestMonthlyOverview:
    def test_one_scan_feeds_every_section(self, db_session):
        alice = _user(db_session, "alice", "ENG")
        bob = _user(db_session, "bob", "ENG")
        apple = _user(db_session, "apple", "")       # a person, despite the prefix
        bot = _user(db_session, "app_bot", "ENG", service=True)
        _spend(db_session, alice, "3.0")
        _spend(db_session, alice, "1.0")
        _spend(db_session, bob, "2.0")
        _spend(db_session, apple, "0.5")
        _spend(db_session, bot, "9.0")

        ov = get_monthly_overview(db_session)

        assert ov["totals"] == {
            "cost": 15.5, "input_tokens": 500, "output_tokens": 50, "requests": 5,
        }
        assert [r["username"] for r in ov["user_leaderboard"]] == ["alice", "bob", "apple"]
        assert [r["username"] for r in ov["app_leaderboard"]] == ["app_bot"]
        assert ov["user_leaderboard"][0]["monthly_cost"] == 4.0
        assert ov["user_leaderboard"][0]["monthly_reqs"] == 2
        assert ov["per_user"][alice.id]["cost"] == 4.0

        depts = {d["department"]: d for d in ov["departments"]}
        assert set(depts) == {"ENG", "Unknown"}   # the app's spend is not a department's
        assert depts["ENG"]["user_count"] == 2
        assert depts["ENG"]["cost"] == 6.0
        assert depts["Unknown"]["user_count"] == 1
        assert [d["department"] for d in ov["departments"]] == ["ENG", "Unknown"]

    def test_leaderboard_is_capped(self, db_session):
        for i in range(12):
            _spend(db_session, _user(db_session, f"u{i}"), str(i + 1))
        ov = get_monthly_overview(db_session)
        assert len(ov["user_leaderboard"]) == 10
        assert ov["user_leaderboard"][0]["username"] == "u11"

    def test_empty_month(self, db_session):
        _user(db_session, "idle")
        ov = get_monthly_overview(db_session)
        assert ov["totals"]["requests"] == 0
        assert ov["user_leaderboard"] == [] and ov["departments"] == []


class TestReportPagesRunOffTheEventLoop:
    """Pages that aggregate usage_logs are plain ``def`` handlers, which
    FastAPI runs in its threadpool. As ``async def`` their synchronous DB
    work ran on the event loop and stalled every stream on the worker."""

    def test_handlers_are_sync(self):
        from app.routers import account_api, admin, dashboard

        for fn in (
            admin.page.admin_page, admin.users.user_table_panel, admin.users.user_detail_panel,
            admin.overview.export_usage_report,
            admin.overview.export_user_backend_costs_csv, admin.users.export_users_csv,
            admin.users.export_access_review,
            dashboard.page.dashboard, dashboard.api.model_breakdown_api,
            account_api.usage_history, account_api.owned_service_accounts, account_api.client_notices,
        ):
            assert not inspect.iscoroutinefunction(fn), fn.__name__
