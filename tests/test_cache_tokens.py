"""Prompt-cache counts kept per request (``usage_logs.cached_tokens`` /
``cache_write_tokens``), summed by the rollup, and reported: ``/v1/usage``
and the weekly usage report's cache hit column.

The cost was always computed from them; until they were stored, nothing
could say how much of the input a backend's prompt cache served.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlmodel import select

from app.core.timeutil import local_today
from app.models.schema import UsageLog
from app.services import usage_rollup
from tests.conftest import auth_header
from tests.test_usage_rollup import _at_local, _log, _user


class TestRecorded:
    def test_the_usage_row_keeps_what_the_cost_was_computed_from(self, db_session, test_user):
        from app.services.billing import _log_usage

        route = {"type": "llm", "input_price_per_1m": 1.0, "output_price_per_1m": 1.0}
        _log_usage(test_user, "m", "llm", 1000, 10, "/v1/messages", route=route,
                   cached_tokens=600, cache_write_tokens=300, backend="bedrock")
        row = db_session.exec(select(UsageLog)).one()
        assert (row.input_tokens, row.cached_tokens, row.cache_write_tokens) == (1000, 600, 300)

    def test_a_backend_that_reports_none_records_zero(self, db_session, test_user):
        from app.services.billing import _log_usage

        _log_usage(test_user, "test-llm", "llm", 100, 10, "/v1/chat/completions")
        row = db_session.exec(select(UsageLog)).one()
        assert (row.cached_tokens, row.cache_write_tokens) == (0, 0)

    def test_a_bad_count_never_loses_the_row(self, db_session, test_user):
        from app.services.billing import _log_usage_sync

        _log_usage_sync(test_user.id, test_user.username, "m", "llm", 10, 1, Decimal("0.1"),
                        "/v1/messages", cached_tokens="many", cache_write_tokens=-5)
        row = db_session.exec(select(UsageLog)).one()
        assert (row.cached_tokens, row.cache_write_tokens) == (0, 0)


class TestSummed:
    def test_the_same_once_rolled_up(self, db_session):
        alice = _user(db_session, "alice")
        day = date(2026, 3, 10)
        _log(db_session, alice, _at_local(day, 9), cached=70, cache_write=20)
        _log(db_session, alice, _at_local(day, 10), cached=5)
        db_session.commit()
        raw = usage_rollup.aggregate(db_session, day, day + timedelta(days=1), ("model",))
        assert (raw[("m1",)]["cached_tokens"], raw[("m1",)]["cache_write_tokens"]) == (75, 20)
        usage_rollup.advance(db_session, now=_at_local(day + timedelta(days=2), 1))
        assert usage_rollup.rolled_through(db_session) >= day
        assert usage_rollup.aggregate(db_session, day, day + timedelta(days=1), ("model",)) == raw


class TestUsageEndpoint:
    def test_per_model_and_for_the_period(self, client, db_session, test_user):
        today = local_today()
        _log(db_session, test_user, _at_local(today, 0, 5), model="test-llm", cached=40)
        _log(db_session, test_user, _at_local(today, 0, 6), model="test-llm", cached=20, cache_write=10)
        db_session.commit()
        body = client.get("/v1/usage", headers=auth_header()).json()
        for period in ("today", "month"):
            block = body[period]
            assert (block["cached_input_tokens"], block["cache_write_input_tokens"]) == (60, 10)
            (row,) = block["models"]
            assert (row["input_tokens"], row["cached_input_tokens"], row["cache_write_input_tokens"]) == (200, 60, 10)


class TestWeeklyReport:
    def test_the_model_table_says_how_much_the_cache_served(self, db_session):
        from app.services import report_content

        alice = _user(db_session, "alice")
        period = report_content.last_week(local_today())
        _log(db_session, alice, _at_local(period.start, 10), model="cached-model", backend="bedrock", cached=25)
        _log(db_session, alice, _at_local(period.start, 11), model="plain-model")
        db_session.commit()
        models = {m["model"]: m for m in report_content.usage_figures(db_session, period)["models"]}
        assert report_content._cache_hit(models["cached-model"]) == 0.25
        # No cache reads reported is not a 0 % hit: shown as "–".
        assert report_content._cache_hit(models["plain-model"]) is None
