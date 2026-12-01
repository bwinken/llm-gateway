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
