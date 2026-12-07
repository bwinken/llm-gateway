"""Prompt-cache counts kept per request (``usage_logs.cached_tokens`` /
``cache_write_tokens``), summed by the rollup, and reported: ``/v1/usage``
and the weekly usage report's cache hit column.

The cost was always computed from them; until they were stored, nothing
could say how much of the input a backend's prompt cache served.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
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


# ── Local (vLLM) chat completions and translated Messages ──
#
# vLLM reports ``usage.prompt_tokens_details.cached_tokens`` only when it is
# started with ``--enable-prompt-tokens-details``. With the flag the count is
# recorded (and priced, where the model has a cached price); without it the
# request is served exactly as before and the count is 0.

def _chat_body(usage: dict) -> dict:
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": "real-llm-v1",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
        "usage": usage,
    }


def _chat_stream(usage: dict) -> list[str]:
    import json

    last = {"id": "c", "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
    return [
        'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":"Hi"},"finish_reason":null}]}',
        "data: " + json.dumps(last),
        "data: [DONE]",
    ]


_WITH_FLAG = {"prompt_tokens": 1000, "completion_tokens": 5, "total_tokens": 1005,
              "prompt_tokens_details": {"cached_tokens": 800}}
_WITHOUT_FLAG = {"prompt_tokens": 1000, "completion_tokens": 5, "total_tokens": 1005}
_CHAT = {"model": "test-llm", "messages": [{"role": "user", "content": "Hi"}]}
_MESSAGES = {"model": "test-llm", "max_tokens": 50, "messages": [{"role": "user", "content": "Hi"}]}


class TestLocalChatAndMessages:
    def _ask(self, client, path: str, body: dict, usage: dict, stream: bool):
        import httpx
        from unittest.mock import AsyncMock, patch

        from tests.conftest import FakeStreamResponse, make_httpx_response

        mock = client.__httpx_mock__
        if stream:
            request = httpx.Request("POST", "http://mock-llm:8000/v1/chat/completions")
            with patch.object(mock, "build_request", return_value=request), \
                    patch.object(mock, "send", AsyncMock(return_value=FakeStreamResponse(_chat_stream(usage)))):
                response = client.post(path, json={**body, "stream": True}, headers=auth_header())
                response.read()
        else:
            with patch.object(mock, "post", AsyncMock(return_value=make_httpx_response(200, _chat_body(usage)))):
                response = client.post(path, json=body, headers=auth_header())
        assert response.status_code == 200, response.text
        return response

    def _row(self, db_session) -> UsageLog:
        return db_session.exec(select(UsageLog)).one()

    @pytest.mark.parametrize("path,body", [("/v1/chat/completions", _CHAT), ("/v1/messages", _MESSAGES)])
    @pytest.mark.parametrize("stream", [False, True])
    def test_what_vllm_reports_is_recorded(self, client, db_session, test_user, path, body, stream):
        self._ask(client, path, body, _WITH_FLAG, stream)
        row = self._row(db_session)
        assert (row.endpoint, row.input_tokens, row.cached_tokens) == (path, 1000, 800)

    @pytest.mark.parametrize("path,body", [("/v1/chat/completions", _CHAT), ("/v1/messages", _MESSAGES)])
    @pytest.mark.parametrize("stream", [False, True])
    def test_a_server_without_the_flag_is_served_as_before(self, client, db_session, test_user, path, body, stream):
        """No ``prompt_tokens_details`` at all: no error, the request is
        answered and billed, and the count is 0."""
        self._ask(client, path, body, _WITHOUT_FLAG, stream)
        row = self._row(db_session)
        assert (row.input_tokens, row.output_tokens, row.cached_tokens) == (1000, 5, 0)

    @pytest.mark.parametrize("details", [None, "n/a", [], {}, {"cached_tokens": None}, {"cached_tokens": "many"},
                                         {"cached_tokens": -3}, {"cached_tokens": float("inf")}])
    def test_an_odd_block_reads_as_zero_never_an_error(self, details):
        from app.services.vllm_proxy import _cached_prompt_tokens

        assert _cached_prompt_tokens({"prompt_tokens": 10, "prompt_tokens_details": details}) == 0
        assert _cached_prompt_tokens(None) == 0 and _cached_prompt_tokens("usage") == 0

    def test_the_client_gets_the_answer_it_got_before(self, client, db_session, test_user):
        """The count is for the gateway's record: the Anthropic answer's own
        usage block is not changed by it."""
        with_flag = self._ask(client, "/v1/messages", _MESSAGES, _WITH_FLAG, False).json()
        without = self._ask(client, "/v1/messages", _MESSAGES, _WITHOUT_FLAG, False).json()
        with_flag.pop("id", None), without.pop("id", None)
        assert with_flag == without

    def test_a_cached_price_is_applied_like_on_the_other_local_routes(self, client, db_session, test_user):
        from unittest.mock import patch

        from tests.conftest import TEST_MODEL_ROUTING

        priced = {**TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 10.0, "output_price_per_1m": 0.0,
                  "cached_input_price_per_1m": 1.0}
        with patch.dict(TEST_MODEL_ROUTING, {"test-llm": priced}):
            self._ask(client, "/v1/chat/completions", _CHAT, _WITH_FLAG, False)
        # 200 uncached at $10 / 1M + 800 cached at $1 / 1M.
        assert self._row(db_session).cost_usd == Decimal("0.002800")

    def test_without_a_cached_price_the_cost_is_what_it_was(self, client, db_session, test_user):
        from unittest.mock import patch

        from tests.conftest import TEST_MODEL_ROUTING

        priced = {**TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 10.0, "output_price_per_1m": 0.0}
        with patch.dict(TEST_MODEL_ROUTING, {"test-llm": priced}):
            self._ask(client, "/v1/chat/completions", _CHAT, _WITH_FLAG, False)
        row = self._row(db_session)
        assert (row.cost_usd, row.cached_tokens) == (Decimal("0.010000"), 800)


class TestCacheShares:
    """The share of an input the prompt cache served and the share written
    to it, as the dashboards show them (stats.cache_shares)."""

    def test_percent_of_the_input_weighted_by_tokens(self):
        from app.services.stats import cache_shares

        assert cache_shares(1000, 613, 40) == {"cache_hit": 61.3, "cache_write": 4.0}

    @pytest.mark.parametrize("args", [(0, 0, 0), (1000, 0, 0), (0, 50, 5)])
    def test_nothing_reported_is_no_figure_not_zero_percent(self, args):
        from app.services.stats import cache_shares

        assert cache_shares(*args) == {}

    def test_never_above_one_hundred(self):
        from app.services.stats import cache_shares

        assert cache_shares(100, 250) == {"cache_hit": 100.0}


class TestDashboards:
    def test_the_users_card_and_its_api_say_the_hit_rate(self, client, db_session, test_user):
        today = local_today()
        _log(db_session, test_user, _at_local(today, 0, 5), model="test-llm", cached=40)
        _log(db_session, test_user, _at_local(today, 0, 6), model="test-llm", cached=20, cache_write=10)
        db_session.commit()
        from app.services import dashboard_view

        for period in ("month", "day"):
            groups, _ = dashboard_view.model_breakdown(db_session, test_user, period=period)
            (row,) = groups[0]["rows"]
            assert (row["cache_hit"], row["cache_write"]) == (30.0, 5.0)

    def test_a_model_without_cache_counts_has_no_figure(self, db_session, test_user):
        _log(db_session, test_user, _at_local(local_today(), 0, 5), model="test-llm")
        db_session.commit()
        from app.services import dashboard_view

        groups, _ = dashboard_view.model_breakdown(db_session, test_user)
        (row,) = groups[0]["rows"]
        assert "cache_hit" not in row and "cache_write" not in row

    def test_the_users_own_totals(self, db_session, test_user):
        from app.services.stats import get_user_daily_summary, get_user_monthly_summary

        _log(db_session, test_user, _at_local(local_today(), 0, 5), cached=40, cache_write=10)
        db_session.commit()
        for summary in (get_user_daily_summary(db_session, test_user.id),
                        get_user_monthly_summary(db_session, test_user.id)):
            assert (summary["cached_tokens"], summary["cache_write_tokens"]) == (40, 10)

    def test_the_admin_card_lists_every_model_and_the_total(self, db_session):
        from app.services.stats import get_cache_by_model

        alice, bob = _user(db_session, "alice"), _user(db_session, "bob")
        now = _at_local(local_today(), 0, 5)
        _log(db_session, alice, now, model="m1", cached=80)
        _log(db_session, bob, now, model="m1", cached=20)
        _log(db_session, bob, now, model="m2")
        db_session.commit()
        views = get_cache_by_model(db_session)
        for period in ("month", "day"):
            view = views[period]
            by_model = {r["model"]: r for r in view["rows"]}
            assert by_model["m1"]["cache_hit"] == 50.0
            assert "cache_hit" not in by_model["m2"]
            # Weighted by tokens over all of it: 100 of 300.
            assert view["total"]["cache_hit"] == 33.3

    def test_an_earlier_day_of_the_month_is_in_the_month_only(self, db_session):
        from app.services.stats import get_cache_by_model

        today = local_today()
        if today.day == 1:
            pytest.skip("the month has no earlier day")
        alice = _user(db_session, "alice")
        _log(db_session, alice, _at_local(today - timedelta(days=1), 9), cached=60)
        _log(db_session, alice, _at_local(today, 0, 5), cached=20)
        db_session.commit()
        views = get_cache_by_model(db_session)
        assert views["month"]["total"]["cache_hit"] == 40.0
        assert views["day"]["total"]["cache_hit"] == 20.0

    def test_the_leaderboard_rows_and_departments_carry_it(self, db_session):
        from app.services.stats import get_monthly_overview

        alice = _user(db_session, "alice")
        _log(db_session, alice, _at_local(local_today(), 0, 5), cached=25)
        db_session.commit()
        overview = get_monthly_overview(db_session)
        (row,) = [r for r in overview["user_leaderboard"] if r["username"] == "alice"]
        assert row["cache_hit"] == 25.0
        assert overview["departments"][0]["cache_hit"] == 25.0


class TestOnThePages:
    """The rendered pages say it (a dash where nothing was reported)."""

    def test_the_dashboard_page(self, client, db_session, test_user):
        from tests.conftest import web_auth_header

        today = local_today()
        _log(db_session, test_user, _at_local(today, 0, 5), model="test-llm", cached=40, cache_write=10)
        _log(db_session, test_user, _at_local(today, 0, 6), model="test-vlm", model_type="vlm")
        db_session.commit()
        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        assert "Cache hit" in body and "Prompt cache" in body
        assert "40.0%" in body and "w 10.0%" in body     # test-llm's row
        assert "20.0%" in body                            # the card: 40 of 200
        # The same shares as bars, the written part beside the read part.
        assert '<span class="gw-cache-read" style="width:40.0%"></span>' in body
        assert '<span class="gw-cache-write" style="width:10.0%"></span>' in body
        assert '<span class="gw-cache-read" style="width:20.0%"></span>' in body
        # The counts behind the month's shares.
        tile = body[body.index('id="month-cache"'):body.index('id="dashPanels"')]
        tile = "".join(tile.split())
        assert "Read<b>40</b>" in tile and "Written<b>10</b>" in tile
        # test-vlm reported no counts: a dash and no bar, never a 0 % hit.
        row = body[body.index('text-t1">test-vlm</code>'):]
        row = row[:row.index("</tr>")]
        assert '<span class="text-t4">–</span>' in row and "gw-cache-cell" not in row

    def test_the_admin_page(self, client, db_session, admin_user, test_user):
        from tests.conftest import web_auth_header

        _log(db_session, test_user, _at_local(local_today(), 0, 5), model="test-llm", cached=40)
        db_session.commit()
        body = client.get(
            "/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"]),
        ).text
        assert 'id="ov-cache"' in body and "Prompt Cache by Model" in body
        assert "40.0%" in body
