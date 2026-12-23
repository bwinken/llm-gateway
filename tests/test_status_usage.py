"""The dashboard's figures by API key, for clients such as a terminal tool:
``GET /v1/status`` (the models an account can use and whether they are up),
``GET /v1/usage`` (its usage per day, today and this month by model),
``GET /v1/service-accounts`` (the service accounts it owns), ``GET /v1/notices`` (its
client-rule notices) and ``GET /v1/settings`` (the client settings it can be
asked about, each with a default and its options)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlmodel import Session, select

from app.models.schema import AppOwner, ClientViolation, UsageLog, User
from tests.conftest import (
    TEST_AZURE_MODELS,
    TEST_MODEL_ROUTING,
    auth_header,
    earlier_today,
    no_nulls,
    web_auth_header,
)


def _spend(db_session: Session, user: User, amount: str, backend: str = "vllm",
           model: str = "test-llm", model_type: str = "llm", **kwargs) -> None:
    kwargs.setdefault("created_at", earlier_today())
    db_session.add(UsageLog(
        user_id=user.id, model=model, model_type=model_type, input_tokens=1000, output_tokens=500,
        cost_usd=Decimal(amount), endpoint="/v1/chat/completions", backend=backend, **kwargs,
    ))
    db_session.commit()


def _update(db_session: Session, user: User, **fields) -> None:
    for key, value in fields.items():
        setattr(user, key, value)
    db_session.add(user)
    db_session.commit()


# GET /v1/notices with nothing to tell: no violation open, and (a second
# category beside them, a block of its own) no model being replaced.
NOTHING_OPEN = {
    "object": "notices", "window_days": 15, "quiet_days": 14, "notices": [],
    "model_changes": {"changes": [], "retiring": [], "patch": {"models": {}}},
}

PATHS = ["/v1/status", "/v1/usage", "/v1/service-accounts", "/v1/notices", "/v1/settings"]


class TestDocsGroups:
    """Each route is in one group of /docs, and the account endpoints in
    their own: what a tool outside this repository is built against is
    found in one place."""

    ACCOUNT = PATHS + ["/v1/me", "/me", "/v1/notices/resolved", "/v1/events"]

    def _operations(self, client) -> dict[tuple[str, str], list[str]]:
        spec = client.get("/openapi.json").json()
        return {
            (method, path): operation.get("tags", [])
            for path, item in spec["paths"].items() for method, operation in item.items()
        }

    def test_every_route_is_in_exactly_one_known_group(self, client):
        import ast
        from pathlib import Path

        tree = ast.parse((Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8"))
        (assign,) = [
            n for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "OPENAPI_TAGS"
        ]
        known = {tag["name"] for tag in ast.literal_eval(assign.value)}
        operations = self._operations(client)
        assert len(operations) > 50
        for key, tags in operations.items():
            assert len(tags) == 1 and tags[0] in known, (key, tags)

    def test_every_account_endpoint_is_described_to_one_plan(self, client):
        """What /docs and openapi.json say about an account endpoint is what
        a tool's author reads. Each has a title and the same sections in the
        same order, so the limits and the errors are always in one place."""
        spec = client.get("/openapi.json").json()
        sections = ["**Sign-in.**", "**Response**", "**Limits and things to know**", "**Errors"]
        seen = 0
        for path in self.ACCOUNT:
            for method, operation in spec["paths"][path].items():
                seen += 1
                where = (method, path)
                # A title someone wrote, not the handler's name turned into words.
                assert operation["summary"] and operation["summary"][0].isupper(), where
                assert " " in operation["summary"], where
                text = operation["description"]
                first = text.splitlines()[0]
                assert first.endswith(".") and len(first) < 200, where
                found = [text.find(section) for section in sections]
                assert all(at > 0 for at in found) and found == sorted(found), (where, found)
                # A table per answer, and it parses as one: a header row and its rule.
                response = text[text.index("**Response**"):]
                assert "| Key | Type | Meaning |\n|---|---|---|\n| `object`" in response, where
                # What every one of them can answer is in the document too.
                assert {"200", "401", "403", "429"} <= set(operation["responses"]), where
                for code in ("401", "403", "429"):
                    assert operation["responses"][code]["description"], (where, code)
        assert seen == len(self.ACCOUNT) == 9

    def test_every_route_outside_admin_is_described_to_the_plan(self, client):
        """The model API, the cloud routes, the sign-in, the version and the
        dashboard are read by the people who build against the gateway too.
        Each has a title someone wrote and the plan's sections in order
        (``app/core/api_docs.py``), and says what it can refuse."""
        spec = client.get("/openapi.json").json()
        sections = ["**Sign-in.**", "**Response", "**Limits and things to know**", "**Errors"]
        groups: dict[str, int] = {}
        for path, item in spec["paths"].items():
            for method, operation in item.items():
                (group,) = operation["tags"]
                if group == "admin":
                    continue
                where = (method, path)
                groups[group] = groups.get(group, 0) + 1
                summary = operation["summary"]
                handler_name = " ".join(word.capitalize() for word in operation["operationId"].split("_"))
                assert not handler_name.startswith(summary), (where, summary)
                text = operation.get("description", "")
                assert text, where
                found = [text.find(section) for section in sections]
                assert all(at > 0 for at in found) and found == sorted(found), (where, found)
                assert len(text.splitlines()[0]) < 200, where
                if path != "/v1/version":
                    refused = [code for code in operation["responses"] if code[0] in "45" and code != "422"]
                    assert refused, where
                    for code in refused:
                        assert operation["responses"][code]["description"], (where, code)
        assert groups == {"account": 9, "v1": 22, "azure": 10, "aws": 8, "auth": 1, "mcp": 1, "webhooks": 1, "hooks": 1, "health": 2, "web": 17}

    def test_the_model_api_says_what_any_of_its_routes_can_refuse(self, client):
        paths = client.get("/openapi.json").json()["paths"]
        for path in ("/v1/chat/completions", "/v1/embeddings", "/azure/v1/messages", "/aws/v1/chat/completions"):
            assert {"400", "401", "403", "429", "502"} <= set(paths[path]["post"]["responses"]), path
        # The routes that hold a slot say so, and the cloud routes say there is no on-prem stand-in.
        assert "in flight" in paths["/v1/chat/completions"]["post"]["responses"]["429"]["description"]
        assert "in flight" not in paths["/v1/embeddings"]["post"]["responses"]["429"]["description"]
        assert "access" in paths["/azure/v1/chat/completions"]["post"]["responses"]["403"]["description"]
        assert "X-Guardrails" in paths["/v1/messages"]["post"]["responses"]["400"]["description"]
        # A body in someone else's format has no schema of the gateway's own.
        ok = paths["/v1/chat/completions"]["post"]["responses"]["200"]
        assert "OpenAI Chat Completions" in ok["description"]

    def test_a_route_lists_its_own_errors_and_limits(self, client):
        paths = client.get("/openapi.json").json()["paths"]
        assert {"400", "503"} <= set(paths["/v1/notices/resolved"]["post"]["responses"])
        assert {"400", "503"} <= set(paths["/v1/events"]["post"]["responses"])
        events = paths["/v1/events"]["post"]
        assert "300 events" in events["responses"]["429"]["description"]
        assert "At most 300 events an hour" in events["description"]
        # The numbers a description states are the code's.
        from app.services import account_view, client_events, client_rules

        assert client_events.MAX_PER_HOUR == 300 and account_view.USAGE_MAX_DAYS == 90
        assert "`1` to `90`" in paths["/v1/usage"]["get"]["description"]
        notices = paths["/v1/notices"]["get"]["description"]
        assert f"({client_rules.WINDOW_DAYS})" in notices and f"({client_rules.RESOLVED_QUIET_DAYS})" in notices

    def test_the_account_endpoints_are_one_group(self, client):
        operations = self._operations(client)
        account = sorted({path for (_, path), tags in operations.items() if tags == ["account"]})
        assert account == sorted(self.ACCOUNT)


class TestAuth:
    @pytest.mark.parametrize("path", PATHS)
    def test_needs_a_key(self, client, test_user, path):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=auth_header("sk-nope")).status_code == 401

    @pytest.mark.parametrize("path", PATHS)
    def test_answers_when_the_budget_is_spent(self, client, db_session, test_user, path):
        # That is when people look.
        _spend(db_session, test_user, "120")
        assert client.get("/v1/models", headers=auth_header()).status_code == 429
        assert client.get(path, headers=auth_header()).status_code == 200

    @pytest.mark.parametrize("path", PATHS)
    def test_disabled_account(self, client, db_session, test_user, path):
        _update(db_session, test_user, is_disabled=True)
        assert client.get(path, headers=auth_header()).status_code == 403

    @pytest.mark.parametrize("path", PATHS)
    def test_not_billed(self, client, db_session, test_user, path):
        assert client.get(path, headers=auth_header()).status_code == 200
        assert db_session.exec(select(UsageLog)).all() == []


class TestStatus:
    def _status(self, client, headers=None):
        resp = client.get("/v1/status", headers=headers or auth_header())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert no_nulls(body), body
        return body

    def test_lists_what_the_account_can_use(self, client, test_user):
        body = self._status(client)
        assert body["object"] == "status"
        by_id = {m["id"]: m for m in body["models"]}
        assert by_id["test-llm"]["backend"] == "onprem"
        assert by_id["azure-gpt-4"]["backend"] == "azure"
        assert by_id["bedrock-claude"]["backend"] == "aws"
        # Every type, not only the chat models /v1/models lists.
        assert "test-embedding" in by_id
        assert by_id["test-vlm"]["display_name"] == "Test VLM"
        assert by_id["test-vlm"]["context_window"] == 32768
        # The price a request is billed at ([pricing.llm] here).
        assert by_id["test-llm"]["input_price_per_1m"] == 0.5
        assert by_id["test-llm"]["output_price_per_1m"] == 1.5

    def test_declared_capabilities_are_passed_on(self, client, test_user):
        # The same metadata /v1/models carries (the dashboard's badges);
        # what the config does not declare is left out, never null.
        by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert by_id["test-vlm"]["supports_tools"] is True
        assert by_id["test-vlm"]["supports_vision"] is True
        assert by_id["test-vlm"]["max_output_tokens"] == 4096
        assert "supports_tools" not in by_id["test-llm"]
        routing = {**TEST_MODEL_ROUTING, "test-llm": {**TEST_MODEL_ROUTING["test-llm"], "is_reasoning": False}}
        with patch("app.core.config.get_model_routing_snapshot", return_value=routing):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert by_id["test-llm"]["is_reasoning"] is False

    def test_cache_prices_are_the_billed_ones(self, client, test_user):
        # From the same dict as the input price, as billing reads them: a
        # model's own pair carries its cache prices; without the pair the
        # type's prices apply, and a cache price on the entry alone is not
        # billed, so it is not shown either.
        own = {
            **TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 3.0, "output_price_per_1m": 15.0,
            "cached_input_price_per_1m": 0.3, "cache_write_input_price_per_1m": 3.75,
        }
        stray = {**TEST_MODEL_ROUTING["test-vlm"], "cached_input_price_per_1m": 0.01}
        routing = {**TEST_MODEL_ROUTING, "test-llm": own, "test-vlm": stray}
        with patch("app.core.config.get_model_routing_snapshot", return_value=routing):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert by_id["test-llm"]["cached_input_price_per_1m"] == 0.3
        assert by_id["test-llm"]["cache_write_input_price_per_1m"] == 3.75
        assert "cached_input_price_per_1m" not in by_id["test-vlm"]
        assert "cache_write_input_price_per_1m" not in by_id["test-embedding"]

        from decimal import Decimal

        from app.services.billing import _calc_cost
        # 1M input of which 400K read and 100K written, priced as shown.
        shown = by_id["test-llm"]
        expected = Decimal(str(round(
            0.5 * shown["input_price_per_1m"] + 0.4 * shown["cached_input_price_per_1m"]
            + 0.1 * shown["cache_write_input_price_per_1m"], 6)))
        cost = _calc_cost(own, "llm", 1_000_000, 0, cached_tokens=400_000, cache_write_tokens=100_000)
        assert Decimal(str(cost)).quantize(Decimal("0.000001")) == expected

    def test_reasoning_effort_levels(self, client, test_user):
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {**TEST_MODEL_ROUTING["test-llm"], "is_reasoning": True,
                         "reasoning_efforts": ["medium", "low", "xhigh"],
                         "reasoning_effort_map": {"high": "xhigh"}},
            "test-vlm": {**TEST_MODEL_ROUTING["test-vlm"], "reasoning_efforts": []},
        }
        with patch("app.core.config.get_model_routing_snapshot", return_value=routing):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert by_id["test-llm"]["reasoning_efforts"] == ["low", "medium", "xhigh"]
        assert by_id["test-llm"]["reasoning_effort_rewrites"] == {"high": "xhigh"}
        # None accepted is said; nothing declared (pass-through) is left out.
        assert by_id["test-vlm"]["reasoning_efforts"] == []
        assert "reasoning_effort_rewrites" not in by_id["test-vlm"]
        assert "reasoning_efforts" not in by_id["test-embedding"]

    def test_up_down_and_load(self, client, test_user):
        down = TEST_MODEL_ROUTING["test-vlm"]["base_url"]
        busy = TEST_MODEL_ROUTING["test-llm"]["base_url"]
        with (
            patch("app.services.model_catalog.is_alive", side_effect=lambda url: url != down),
            patch("app.services.model_catalog.get_metrics",
                  side_effect=lambda url: {"running": 3, "waiting": 1} if url == busy else None),
        ):
            body = self._status(client)
        by_id = {m["id"]: m for m in body["models"]}
        assert by_id["test-llm"] == {
            "id": "test-llm", "backend": "onprem", "type": "llm", "state": "up",
            "running": 3, "waiting": 1, "input_price_per_1m": 0.5, "output_price_per_1m": 1.5,
        }
        assert by_id["test-vlm"]["state"] == "down"
        assert "running" not in by_id["test-vlm"]
        # The gateway does not probe cloud models.
        assert by_id["azure-gpt-4"]["state"] == "unchecked"
        total = len(TEST_MODEL_ROUTING)
        assert body["onprem"] == {"total": total, "up": total - 1, "down": ["test-vlm"]}

    def test_a_down_model_names_where_its_requests_go(self, client, test_user):
        # The request path's own rule (model_fallback.pick): test-vlm down,
        # chat requests for it go to the first llm / vlm that is up.
        down = TEST_MODEL_ROUTING["test-vlm"]["base_url"]
        with patch("app.services.model_catalog.is_alive", side_effect=lambda url: url != down):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert by_id["test-vlm"]["falls_back_to"] == "test-llm"
        assert "falls_back_to" not in by_id["test-llm"]  # up: nothing to say

    def test_no_stand_in_and_hidden_stand_ins_are_not_named(self, client, test_user):
        llm, vlm = TEST_MODEL_ROUTING["test-llm"]["base_url"], TEST_MODEL_ROUTING["test-vlm"]["base_url"]
        with patch("app.services.model_catalog.is_alive", side_effect=lambda url: url not in (llm, vlm)):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert "falls_back_to" not in by_id["test-vlm"]  # no llm / vlm is up: no promise
        routing = {**TEST_MODEL_ROUTING, "test-llm": {**TEST_MODEL_ROUTING["test-llm"], "hidden": True}}
        with (
            patch("app.core.config.get_model_routing_snapshot", return_value=routing),
            patch("app.services.model_catalog.is_alive", side_effect=lambda url: url != vlm),
        ):
            by_id = {m["id"]: m for m in self._status(client)["models"]}
        assert "falls_back_to" not in by_id["test-vlm"]  # a hidden alias is never shown

    def test_cloud_models_need_access(self, client, db_session, test_user):
        _update(db_session, test_user, can_use_azure=False, can_use_bedrock=False)
        backends = {m["backend"] for m in self._status(client)["models"]}
        assert backends == {"onprem"}

    def test_the_stored_admin_flag_shows_nothing_more(self, client, admin_user):
        # users.is_admin is retired: an API key sees what its own flags allow.
        body = self._status(client, headers=auth_header(admin_user.api_key))
        assert {m["backend"] for m in body["models"]} == {"onprem"}

    def test_hidden_models_are_left_out(self, client, test_user):
        routing = {**TEST_MODEL_ROUTING, "staged": {**TEST_MODEL_ROUTING["test-llm"], "hidden": True}}
        azure = {**TEST_AZURE_MODELS, "azure-staged": {**TEST_AZURE_MODELS["azure-gpt-4"], "hidden": True}}
        with (
            patch("app.core.config.get_model_routing_snapshot", return_value=routing),
            patch("app.core.config.get_azure_models_snapshot", return_value=azure),
        ):
            ids = [m["id"] for m in self._status(client)["models"]]
        assert "staged" not in ids and "azure-staged" not in ids
        assert "test-llm" in ids

    def test_the_one_display_order(self, client, test_user):
        # Backends in turn, and within each the order every page uses
        # (model_order): by type first.
        models = self._status(client)["models"]
        backends = [m["backend"] for m in models]
        assert backends == sorted(backends, key=["onprem", "azure", "aws"].index)
        onprem_types = [m["type"] for m in models if m["backend"] == "onprem"]
        from app.services.model_order import type_rank
        assert onprem_types == sorted(onprem_types, key=type_rank)
        with patch("app.core.config.get_display_order_snapshot",
                   return_value={"vllm": [], "azure": ["azure-embed", "azure-gpt-4"], "bedrock": []}):
            azure = [m["id"] for m in self._status(client)["models"] if m["backend"] == "azure"]
        assert azure == ["azure-gpt-4", "azure-embed"]  # type still comes first


class TestUsage:
    def _usage(self, client, **params):
        resp = client.get("/v1/usage", params=params, headers=auth_header())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert no_nulls(body), body
        return body

    def test_one_row_per_day_today_last(self, client, db_session, test_user):
        from app.core.timeutil import local_today

        _spend(db_session, test_user, "2.5")
        _spend(db_session, test_user, "4", created_at=datetime.now(timezone.utc) - timedelta(days=2))
        body = self._usage(client)
        assert body["object"] == "usage"
        assert body["timezone"] == "Asia/Taipei"
        days = body["days"]
        today = local_today()
        assert [d["date"] for d in days] == [(today - timedelta(days=6 - i)).isoformat() for i in range(7)]
        assert days[-1] == {
            "date": today.isoformat(), "requests": 1, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 2.5,
        }
        # Quiet days are there as zeros, and the older spend is on its own day.
        assert sum(d["cost_usd"] for d in days) == 6.5
        assert sum(1 for d in days if d["requests"] == 0) == 5

    def test_days_parameter(self, client, test_user):
        assert len(self._usage(client, days=1)["days"]) == 1
        assert len(self._usage(client, days=30)["days"]) == 30
        for bad in (0, 91, "x"):
            assert client.get(f"/v1/usage?days={bad}", headers=auth_header()).status_code == 422

    def test_this_month_by_model(self, client, db_session, test_user):
        _spend(db_session, test_user, "3")
        _spend(db_session, test_user, "1")
        _spend(db_session, test_user, "2", backend="azure", model="azure-gpt-4")
        _spend(db_session, test_user, "0.5", backend="bedrock", model="bedrock-claude")
        month = self._usage(client)["month"]
        assert month["month"] == datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m")
        assert month["cost_usd"] == 6.5
        assert month["requests"] == 4
        assert [(m["model"], m["backend"], m["requests"], m["cost_usd"]) for m in month["models"]] == [
            ("test-llm", "onprem", 2, 4.0),
            ("azure-gpt-4", "azure", 1, 2.0),
            ("bedrock-claude", "aws", 1, 0.5),
        ]

    def test_today_by_model(self, client, db_session, test_user):
        # The dashboard's Cost by Model card, on "Today".
        from app.core.timeutil import local_today

        _spend(db_session, test_user, "3")
        _spend(db_session, test_user, "2", backend="azure", model="azure-gpt-4")
        _spend(db_session, test_user, "9", created_at=datetime.now(timezone.utc) - timedelta(days=2))
        body = self._usage(client)
        today = body["today"]
        assert today["date"] == local_today().isoformat() == body["days"][-1]["date"]
        assert today["cost_usd"] == 5.0 == body["days"][-1]["cost_usd"]
        assert today["requests"] == 2
        assert [(m["model"], m["backend"], m["cost_usd"]) for m in today["models"]] == [
            ("test-llm", "onprem", 3.0), ("azure-gpt-4", "azure", 2.0),
        ]
        # The same keys for both periods, but for the month's alone: the account's rank.
        assert set(today) - {"date"} == set(body["month"]) - {"month", "rank"}
        assert body["month"]["rank"] == {"by_cost": 1, "by_tokens": 1, "of": 1}

    def test_a_revoked_backend_is_left_out_of_the_month(self, client, db_session, test_user):
        # Same as the dashboard: nothing of a cloud backend the account may
        # no longer use, rows and total alike.
        _spend(db_session, test_user, "3")
        _spend(db_session, test_user, "2", backend="azure", model="azure-gpt-4")
        _update(db_session, test_user, can_use_azure=False)
        body = self._usage(client)
        for block in (body["month"], body["today"]):
            assert [m["model"] for m in block["models"]] == ["test-llm"]
            assert block["cost_usd"] == 3.0

    def test_same_numbers_once_rolled_up(self, client, db_session, test_user):
        from app.services import usage_rollup

        _spend(db_session, test_user, "4", created_at=datetime.now(timezone.utc) - timedelta(days=2))
        _spend(db_session, test_user, "1")
        before = self._usage(client)
        usage_rollup.advance(db_session, now=datetime.now(timezone.utc))
        assert self._usage(client) == before

    def test_runs_off_the_event_loop(self):
        # It reads usage and awaits nothing: a plain def, so FastAPI runs it
        # in the threadpool and a slow query cannot stall the streams.
        import inspect

        from app.routers import account_api

        assert not inspect.iscoroutinefunction(account_api.usage_history)


class TestMe:
    def test_says_when_the_key_is_of_the_older_format(self, client, db_session, test_user):
        from app.models.schema import issue_api_key

        # The fixture's key is not one the gateway issues today.
        assert client.get("/v1/me", headers=auth_header()).json()["legacy_key"] is True
        issue_api_key(test_user)
        _update(db_session, test_user)
        body = client.get("/v1/me", headers=auth_header(test_user.api_key)).json()
        assert body["legacy_key"] is False
        assert test_user.api_key not in str(body)


class TestApps:
    def _app(self, db_session, owner: User, name: str, **fields) -> User:
        fields.setdefault("daily_limit_usd", 50.0)
        app = User(username=name, password_hash="x", api_key=f"sk-{name}-secret", **fields)
        db_session.add(app)
        db_session.commit()
        db_session.refresh(app)
        db_session.add(AppOwner(app_id=app.id, owner_id=owner.id))
        db_session.commit()
        return app

    def _apps(self, client, headers=None):
        resp = client.get("/v1/service-accounts", headers=headers or auth_header())
        assert resp.status_code == 200, resp.text
        assert no_nulls(resp.json()), resp.text
        return resp

    def test_none(self, client, test_user):
        body = self._apps(client).json()
        assert body["object"] == "service_accounts"
        assert body["service_accounts"] == []

    def test_owned_apps_with_this_months_usage(self, client, db_session, test_user):
        batch = self._app(db_session, test_user, "app_batch10")
        batch2 = self._app(db_session, test_user, "app_batch2", daily_limit_usd=0.0)
        _spend(db_session, batch, "1.5")
        _spend(db_session, batch, "2")
        body = self._apps(client).json()
        assert body["month"] == datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m")
        # Neither acts for its users (X-On-Behalf-Of), so nothing went through them.
        nothing_for_users = {
            "acts_for_users": False,
            "on_behalf": {"users": 0, "requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
        }
        # Each has its id and its key masked: enough to recognise, not to use.
        rows = body["service_accounts"]
        assert [row.pop("id") for row in rows] == [batch2.id, batch.id]
        for row, key in zip(rows, ("sk-app_batch2-secret", "sk-app_batch10-secret")):
            masked = row.pop("api_key_masked")
            assert masked not in ("", key) and masked.endswith(key[-4:]) and len(masked) < len(key)
        assert rows == [
            {"username": "app_batch2", "daily_limit_usd": 0.0, "legacy_key": True,
             "month": {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "models": []},
             **nothing_for_users},
            {"username": "app_batch10", "daily_limit_usd": 50.0, "legacy_key": True,
             "month": {"requests": 2, "input_tokens": 2000, "output_tokens": 1000, "cost_usd": 3.5, "models": [
                 {"model": "test-llm", "backend": "onprem", "type": "llm",
                  "requests": 2, "input_tokens": 2000, "output_tokens": 1000, "cost_usd": 3.5,
                  "cached_input_tokens": 0, "cache_write_input_tokens": 0},
             ]},
             **nothing_for_users},
        ]

    def test_this_months_usage_per_model(self, client, db_session, test_user):
        # A service account is named anything; the name decides nothing.
        etl = self._app(db_session, test_user, "billing-etl", is_service_account=True)
        _spend(db_session, etl, "1", backend="bedrock", model="bedrock-claude")
        _spend(db_session, etl, "2", backend="azure", model="azure-gpt-4")
        _spend(db_session, etl, "0.25", model="test-vlm", model_type="vlm")
        _spend(db_session, etl, "0.5")
        _spend(db_session, etl, "0.5")
        last_month = (datetime.now(timezone.utc).replace(day=1) - timedelta(days=5)).replace(tzinfo=None)
        _spend(db_session, etl, "9", created_at=last_month)
        (app,) = self._apps(client).json()["service_accounts"]
        assert app["username"] == "billing-etl"
        # The dashboard's order: backends in turn, each by type then catalog order.
        assert [(m["model"], m["backend"], m["requests"], m["cost_usd"]) for m in app["month"]["models"]] == [
            ("test-llm", "onprem", 2, 1.0), ("test-vlm", "onprem", 1, 0.25),
            ("azure-gpt-4", "azure", 1, 2.0), ("bedrock-claude", "aws", 1, 1.0),
        ]
        # The rows are the bill: they add up to the month.
        assert app["month"]["cost_usd"] == 4.25 == sum(m["cost_usd"] for m in app["month"]["models"])
        assert app["month"]["requests"] == 5

    def test_cloud_rows_show_whatever_the_owners_own_access(self, client, db_session, test_user):
        # It is the service account's bill, not the owner's model list.
        etl = self._app(db_session, test_user, "billing-etl", is_service_account=True)
        _spend(db_session, etl, "2", backend="azure", model="azure-gpt-4")
        _update(db_session, test_user, can_use_azure=False, can_use_bedrock=False)
        (app,) = self._apps(client).json()["service_accounts"]
        assert [m["backend"] for m in app["month"]["models"]] == ["azure"]

    def test_the_older_route_is_gone(self, client, test_user):
        # /v1/apps was this endpoint's first name; nothing answers there now.
        assert client.get("/v1/apps", headers=auth_header()).status_code == 404
        body = self._apps(client).json()
        assert set(body) == {"object", "month", "service_accounts", "withheld"}
        for method in ("post", "put", "delete"):
            assert getattr(client, method)("/v1/service-accounts", headers=auth_header()).status_code == 405

    def test_an_apps_key_is_never_returned(self, client, db_session, test_user):
        # A leaked personal key must not open the app accounts behind it.
        self._app(db_session, test_user, "app_batch")
        resp = self._apps(client)
        assert "sk-app_batch-secret" not in resp.text
        # Masked, it tells the owner which key it is and opens nothing.
        [row] = resp.json()["service_accounts"]
        assert {key for key in row if "key" in key} == {"api_key_masked", "legacy_key"}
        assert row["api_key_masked"].endswith("cret") and len(row["api_key_masked"]) < len("sk-app_batch-secret")
        # And who the application was used for is never told to a key.
        assert "sent_for" not in resp.text and "top_users" not in resp.text

    def test_only_the_callers_own(self, client, db_session, test_user, admin_user):
        self._app(db_session, admin_user, "app_theirs")
        assert self._apps(client).json()["service_accounts"] == []
        theirs = self._apps(client, headers=auth_header(admin_user.api_key)).json()["service_accounts"]
        assert [a["username"] for a in theirs] == ["app_theirs"]

    def test_runs_off_the_event_loop(self):
        import inspect

        from app.routers import account_api

        assert not inspect.iscoroutinefunction(account_api.owned_service_accounts)
        assert not inspect.iscoroutinefunction(account_api.client_notices)


AUTO = "CC001"      # on by default, fixed by a setting
OUTDATED = "CC003"  # fixed by updating Claude Code: no setting can do it


class TestNotices:
    def _now(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def _violation(self, db_session, rule_id: str, username: str = "testuser", **kw) -> ClientViolation:
        kw.setdefault("last_seen_at", self._now())
        row = ClientViolation(rule_id=rule_id, username=username, first_seen_at=kw["last_seen_at"], **kw)
        db_session.add(row)
        db_session.commit()
        return row

    def _configure(self, db_session, rule_id: str, **kw):
        from app.services import client_rules

        rule = client_rules.get_rule(db_session, rule_id)
        values = dict(
            enabled=True, action=rule.action, title=rule.title, message=rule.message,
            patch=rule.patch, patch_azure=rule.patch_azure, patch_aws=rule.patch_aws,
            email_subject=rule.email_subject,
        )
        values.update(kw)
        client_rules.save_settings(db_session, rule.check, values, updated_by="test")
        client_rules.refresh()

    def _notices(self, client, headers=None) -> dict:
        resp = client.get("/v1/notices", headers=headers or auth_header())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert no_nulls(body), body
        return body

    def test_nothing_open(self, client, test_user):
        assert self._notices(client) == NOTHING_OPEN

    def test_what_the_dashboard_panel_shows(self, client, db_session, test_user):
        self._violation(db_session, AUTO, client_version="2.1.280")
        body = self._notices(client)
        (notice,) = body["notices"]
        assert notice["id"] == AUTO
        assert notice["title"] and notice["message"]
        assert notice["client_version"] == "2.1.280"
        assert notice["last_seen_at"].endswith("+08:00")
        # The fix as data: what to set in the env block of settings.json.
        assert notice["patch"]["set"]["CLAUDE_CODE_AUTO_MODE_SERVER"] == "0"
        assert notice["patch"]["unset"] == []
        # The same text the dashboard shows comes from the same patch.
        page = client.get("/dashboard", headers={"Authorization": "Bearer " + _jwt()}).text
        assert notice["title"] in page
        assert body["patch"]["covers"] == [AUTO] and body["patch"]["manual"] == []
        assert body["patch"]["set"] == notice["patch"]["set"]

    def test_one_patch_for_everything_and_what_it_cannot_fix(self, client, db_session, test_user):
        self._configure(db_session, OUTDATED)
        self._violation(db_session, AUTO)
        self._violation(db_session, OUTDATED)
        body = self._notices(client)
        assert [n["id"] for n in body["notices"]] == [AUTO, OUTDATED]
        assert "patch" not in body["notices"][1]  # no setting updates Claude Code
        assert body["patch"]["covers"] == [AUTO]
        assert body["patch"]["manual"] == [OUTDATED]

    def test_only_manual_fixes_still_say_so(self, client, db_session, test_user):
        self._configure(db_session, OUTDATED)
        self._violation(db_session, OUTDATED)
        body = self._notices(client)
        assert body["patch"] == {"set": {}, "unset": [], "covers": [], "manual": [OUTDATED]}

    def test_a_variable_to_remove_is_listed_not_null(self, client, db_session, test_user):
        self._configure(db_session, AUTO, patch='{"CLAUDE_CODE_AUTO_MODE_SERVER": "0", "OLD_SETTING": null}')
        self._violation(db_session, AUTO)
        patch_ = self._notices(client)["notices"][0]["patch"]
        assert patch_["unset"] == ["OLD_SETTING"]
        assert "OLD_SETTING" not in patch_["set"]

    def test_the_patch_follows_the_accounts_access(self, client, db_session, test_user):
        self._configure(db_session, AUTO, patch='{"A": "base"}', patch_azure='{"A": "azure"}')
        self._violation(db_session, AUTO)
        assert self._notices(client)["patch"]["set"]["A"] == "azure"
        _update(db_session, test_user, can_use_azure=False)
        assert self._notices(client)["patch"]["set"]["A"] == "base"

    def test_resolved_old_and_other_peoples_are_left_out(self, client, db_session, test_user):
        from app.services import client_rules

        self._violation(db_session, AUTO, username="someone-else")
        assert self._notices(client)["notices"] == []
        old = self._now() - timedelta(days=client_rules.WINDOW_DAYS + 1)
        self._violation(db_session, AUTO, last_seen_at=old)
        assert self._notices(client)["notices"] == []
        for row in db_session.exec(select(ClientViolation)).all():
            db_session.delete(row)
        db_session.commit()
        self._violation(db_session, AUTO)
        assert len(self._notices(client)["notices"]) == 1
        assert client_rules.resolve(db_session, AUTO, "testuser")
        assert self._notices(client) == NOTHING_OPEN

    def test_a_key_is_never_in_a_patch(self, client, db_session, test_user):
        self._violation(db_session, AUTO)
        assert test_user.api_key not in client.get("/v1/notices", headers=auth_header()).text

    def test_read_only(self, client, db_session, test_user):
        # Reporting a notice as fixed has its own route; this one only reads.
        self._violation(db_session, AUTO)
        for method in ("post", "put", "delete"):
            assert getattr(client, method)("/v1/notices", headers=auth_header()).status_code == 405
        assert len(self._notices(client)["notices"]) == 1

    def test_a_broken_store_reads_as_nothing_open(self, client, test_user):
        with patch("app.services.client_rules.notices_for", side_effect=RuntimeError("no table")):
            assert self._notices(client)["notices"] == []


class TestNoticesResolved:
    """``POST /v1/notices/resolved``: *I've applied it* for a client that is
    not a browser. The one write an API key has on its account."""

    PATH = "/v1/notices/resolved"
    _now = TestNotices._now
    _violation = TestNotices._violation
    _configure = TestNotices._configure
    _notices = TestNotices._notices

    def _resolve(self, client, body=None, headers=None):
        return client.post(self.PATH, json=body, headers=headers or auth_header())

    def test_everything_open_without_a_body(self, client, db_session, test_user):
        self._violation(db_session, AUTO)
        self._violation(db_session, OUTDATED)
        self._configure(db_session, OUTDATED)
        resp = client.post(self.PATH, headers=auth_header())
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"object": "notices.resolved", "resolved": [AUTO, OUTDATED]}
        assert self._notices(client)["notices"] == []

    def test_only_the_ones_named(self, client, db_session, test_user):
        self._violation(db_session, AUTO)
        self._violation(db_session, OUTDATED)
        self._configure(db_session, OUTDATED)
        assert self._resolve(client, {"ids": [OUTDATED]}).json()["resolved"] == [OUTDATED]
        assert [n["id"] for n in self._notices(client)["notices"]] == [AUTO]

    def test_what_the_dashboard_button_does(self, client, db_session, test_user):
        from app.services import client_rules

        row = self._violation(db_session, AUTO)
        self._resolve(client, {"ids": [AUTO]})
        db_session.refresh(row)
        assert client_rules.is_resolved(row)
        # As after the dashboard's button: left alone for the quiet days, and
        # reopened by a violation after them.
        row.last_seen_at = row.resolved_at + timedelta(minutes=5)
        db_session.add(row)
        db_session.commit()
        assert self._notices(client)["notices"] == []
        row.resolved_at -= timedelta(days=client_rules.RESOLVED_QUIET_DAYS + 1)
        db_session.add(row)
        db_session.commit()
        assert len(self._notices(client)["notices"]) == 1

    def test_nothing_open_is_not_an_error(self, client, db_session, test_user):
        assert self._resolve(client).json() == {"object": "notices.resolved", "resolved": []}
        self._violation(db_session, AUTO)
        assert self._resolve(client, {"ids": ["CC999", OUTDATED]}).json()["resolved"] == []
        assert self._resolve(client, {"ids": [AUTO]}).json()["resolved"] == [AUTO]
        assert self._resolve(client, {"ids": [AUTO]}).json()["resolved"] == []  # said twice

    def test_only_the_callers_own(self, client, db_session, test_user):
        other = self._violation(db_session, AUTO, username="someone-else")
        assert self._resolve(client).json()["resolved"] == []
        db_session.refresh(other)
        assert other.resolved_at is None

    @pytest.mark.parametrize("ids", ["CC001", [1], [["CC001"]], ["CC001"] * 51, {"CC001": True}])
    def test_a_malformed_list_is_refused(self, client, db_session, test_user, ids):
        row = self._violation(db_session, AUTO)
        assert self._resolve(client, {"ids": ids}).status_code == 400
        db_session.refresh(row)
        assert row.resolved_at is None

    def test_needs_a_key_and_answers_over_budget(self, client, db_session, test_user):
        assert client.post(self.PATH).status_code in (401, 403)
        assert self._resolve(client, headers=auth_header("sk-not-a-key")).status_code == 401
        _update(db_session, test_user, daily_limit_usd=1.0)
        _spend(db_session, test_user, "5.0")
        self._violation(db_session, AUTO)
        assert self._resolve(client).json()["resolved"] == [AUTO]
        _update(db_session, test_user, is_disabled=True)
        assert self._resolve(client).status_code == 403

    def test_it_is_in_the_audit_log_under_the_account(self, client, db_session, test_user):
        from app.models.schema import AuditLog

        self._violation(db_session, AUTO)
        self._resolve(client, {"ids": [AUTO]})
        (row,) = [r for r in db_session.exec(select(AuditLog)).all() if r.route == self.PATH]
        assert row.actor == "testuser" and row.status == 200 and row.method == "POST"
        assert '"via": "api_key"' in row.detail and AUTO in row.detail
        assert test_user.api_key not in row.detail and "_actor" not in row.detail

    def test_a_refused_key_cannot_fill_the_audit_log(self, client, db_session, test_user):
        from app.models.schema import AuditLog

        self._resolve(client, headers=auth_header("sk-not-a-key"))
        client.post(self.PATH)
        assert [r for r in db_session.exec(select(AuditLog)).all() if r.route == self.PATH] == []

    def test_a_broken_store_is_told(self, client, test_user):
        with patch("app.core.deps.resolve_client_notices", side_effect=RuntimeError("no table")), \
                patch("app.routers.account_api.resolve_client_notices", side_effect=RuntimeError("no table")):
            resp = self._resolve(client)
        assert resp.status_code == 503 and "no table" not in resp.text

    def test_no_other_account_endpoint_writes(self, client, test_user):
        for path in PATHS:
            for method in ("post", "put", "patch", "delete"):
                assert getattr(client, method)(path, headers=auth_header()).status_code == 405, (method, path)

    def test_runs_off_the_event_loop(self):
        import inspect

        from app.routers import account_api

        assert not inspect.iscoroutinefunction(account_api.client_notices_resolved)


MODEL_FIELDS = ["ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_AUTO_MODE_MODEL"]
DISCOVERY = "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"


def _model_field(**extra) -> dict:
    return {"name": "ANTHROPIC_MODEL", "label": "Default model", "description": "Main model.", "type": "model", **extra}


def _choice_field(name: str = "SWITCH", **extra) -> dict:
    field = {
        "name": name, "label": "A switch", "description": "What the switch does.", "type": "choice",
        "default": "1", "options": [{"value": "1", "label": "On"}, {"value": "0", "label": "Off"}],
    }
    field.update(extra)
    return field


@pytest.fixture
def settings_file(tmp_path):
    """Write the site's ``client_settings.json`` (in a temp ``CONFIG_DIR``)."""
    import json

    path = tmp_path / "client_settings.json"
    with patch("app.services.client_settings.SETTINGS_PATH", path):
        def write(*fields: dict) -> None:
            path.write_text(json.dumps({"fields": list(fields)}), encoding="utf-8")
        write.path = path
        yield write


class TestSettings:
    """``GET /v1/settings``: the client settings a tool can offer an account,
    each with a description, a default and its options, from the admin's
    ``client_settings.json``."""

    def _body(self, client, headers=None) -> dict:
        resp = client.get("/v1/settings", headers=headers or auth_header())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert no_nulls(body), body
        return body

    def _fields(self, client, headers=None) -> dict[str, dict]:
        return {field["name"]: field for field in self._body(client, headers)["fields"]}

    def _values(self, field: dict) -> list[str]:
        return [option["value"] for option in field["options"]]

    def _tier(self, db_session, user, azure: bool, aws: bool) -> None:
        _update(db_session, user, can_use_azure=azure, can_use_bedrock=aws)

    # ── The shape, with the shipped example ──

    def test_fields_with_a_description_a_default_and_options(self, client, test_user):
        body = self._body(client)
        assert body["object"] == "settings" and body["client"] == "claude-code"
        assert [field["name"] for field in body["fields"]] == [*MODEL_FIELDS, "CLAUDE_CODE_AUTO_MODE_SERVER", DISCOVERY]
        for field in body["fields"]:
            assert set(field) == {"name", "label", "description", "type", "default", "options"}
            assert field["label"] and field["description"] and field["type"] in ("model", "choice")
            # A client can always apply or preselect the default.
            assert field["default"] and field["default"] in self._values(field)
            assert all(option["label"] for option in field["options"])
        fields = {field["name"]: field for field in body["fields"]}
        assert self._values(fields[DISCOVERY]) == ["1", "0"] and fields[DISCOVERY]["default"] == "1"
        assert self._values(fields["CLAUDE_CODE_AUTO_MODE_SERVER"]) == ["0"]

    def test_the_shipped_example_is_a_valid_file(self):
        from app.services import client_settings

        fields = client_settings.parse(client_settings.EXAMPLE_PATH.read_text(encoding="utf-8"))
        assert [field.name for field in fields][:3] == MODEL_FIELDS

    def test_model_options_are_the_accounts_chat_models(self, client, test_user):
        fields = self._fields(client)
        status = client.get("/v1/status", headers=auth_header()).json()["models"]
        chat = [m["id"] for m in status if m["type"] in ("llm", "vlm")]
        for name in MODEL_FIELDS:
            assert fields[name]["type"] == "model"
            assert self._values(fields[name]) == chat  # the one display order
        options = {option["value"]: option for option in fields["ANTHROPIC_MODEL"]["options"]}
        assert "test-embedding" not in options
        assert options["test-llm"] == {"value": "test-llm", "label": "test-llm", "backend": "onprem"}
        assert options["test-vlm"]["label"] == "Test VLM"
        assert options["azure-gpt-4"]["backend"] == "azure"
        assert options["bedrock-claude"]["backend"] == "aws"

    def test_a_model_field_without_a_default_suggests_the_gateways_fallback(self, client, test_user):
        # Without one, the first model of the account's list.
        assert self._fields(client)["ANTHROPIC_MODEL"]["default"] == "test-llm"
        with patch("app.core.config.FALLBACK_MAP", {"llm": "test-vlm"}):
            assert self._fields(client)["ANTHROPIC_MODEL"]["default"] == "test-vlm"
        with patch("app.core.config.FALLBACK_MAP", {"llm": "not-configured"}):
            assert self._fields(client)["ANTHROPIC_MODEL"]["default"] == "test-llm"

    # ── The admin's file ──

    def test_the_sites_file_replaces_the_example(self, client, test_user, settings_file):
        settings_file(_choice_field(options=[{"value": "1", "label": "On", "description": "Recommended."}, "0"]))
        assert self._body(client)["fields"] == [{
            "name": "SWITCH", "label": "A switch", "description": "What the switch does.", "type": "choice",
            "default": "1",
            "options": [{"value": "1", "label": "On", "description": "Recommended."}, {"value": "0", "label": "0"}],
        }]

    def test_a_file_edited_by_hand_applies_at_the_next_request(self, client, test_user, settings_file):
        import os

        settings_file(_choice_field())
        assert list(self._fields(client)) == ["SWITCH"]
        settings_file(_choice_field("OTHER_SWITCH"))
        os.utime(settings_file.path, ns=(1, 1))  # whatever the clock's resolution
        assert list(self._fields(client)) == ["OTHER_SWITCH"]

    def test_a_broken_file_changes_nothing(self, client, test_user, settings_file):
        from app.services import client_settings

        settings_file(_choice_field())
        assert list(self._fields(client)) == ["SWITCH"]
        settings_file.path.write_text("{not json", encoding="utf-8")
        assert list(self._fields(client)) == ["SWITCH"]  # the last good one
        assert "Not valid JSON" in client_settings.status()["error"]

    # ── Tiers: the account's cloud access ──

    def test_the_default_follows_the_tier(self, client, db_session, test_user, settings_file):
        settings_file(_model_field(default={"everyone": "test-llm", "azure": "azure-gpt-4", "both": "bedrock-claude"}))
        expected = {(False, False): "test-llm", (True, False): "azure-gpt-4",
                    (False, True): "test-llm", (True, True): "bedrock-claude"}
        for (azure, aws), default in expected.items():
            self._tier(db_session, test_user, azure, aws)
            assert self._fields(client)["ANTHROPIC_MODEL"]["default"] == default, (azure, aws)

    def test_the_most_specific_tier_wins(self):
        from app.services.client_settings import pick

        tiered = {"everyone": "e", "azure": "az", "aws": "aw"}
        assert pick(tiered, False, False) == "e"
        assert pick(tiered, True, False) == "az"
        assert pick(tiered, False, True) == "aw"
        assert pick(tiered, True, True) == "aw"  # no "both": aws over azure
        assert pick({**tiered, "both": "b"}, True, True) == "b"
        assert pick({"azure": "az"}, False, False) is None

    def test_the_options_follow_the_tier(self, client, db_session, test_user, settings_file):
        settings_file(
            _model_field(options={"everyone": ["test-llm"], "azure": ["azure-gpt-4", "test-llm"]}),
            _choice_field(default={"everyone": "0", "both": "2"},
                          options={"everyone": ["0", "1"], "both": ["0", "1", "2"]}),
        )
        self._tier(db_session, test_user, False, False)
        fields = self._fields(client)
        assert self._values(fields["ANTHROPIC_MODEL"]) == ["test-llm"]
        assert self._values(fields["SWITCH"]) == ["0", "1"] and fields["SWITCH"]["default"] == "0"
        self._tier(db_session, test_user, True, False)
        assert self._values(self._fields(client)["ANTHROPIC_MODEL"]) == ["azure-gpt-4", "test-llm"]  # the file's order
        self._tier(db_session, test_user, True, True)
        fields = self._fields(client)
        assert self._values(fields["SWITCH"]) == ["0", "1", "2"] and fields["SWITCH"]["default"] == "2"

    def test_a_field_can_be_for_some_tiers_only(self, client, db_session, test_user, settings_file):
        settings_file(_choice_field(default={"azure": "1"}, options={"azure": ["1", "0"]}))
        self._tier(db_session, test_user, False, False)
        assert self._body(client)["fields"] == []
        self._tier(db_session, test_user, True, False)
        assert list(self._fields(client)) == ["SWITCH"]

    def test_a_model_the_account_cannot_use_is_never_offered(self, client, db_session, test_user, settings_file):
        # Listed for everyone, but a cloud model needs the access.
        settings_file(_model_field(default="azure-gpt-4", options=["test-llm", "azure-gpt-4", "no-such-model"]))
        self._tier(db_session, test_user, False, False)
        field = self._fields(client)["ANTHROPIC_MODEL"]
        assert self._values(field) == ["test-llm"] and field["default"] == "test-llm"
        self._tier(db_session, test_user, True, False)
        field = self._fields(client)["ANTHROPIC_MODEL"]
        assert self._values(field) == ["test-llm", "azure-gpt-4"] and field["default"] == "azure-gpt-4"

    def test_the_stored_admin_flag_shows_nothing_more(self, client, admin_user):
        field = self._fields(client, headers=auth_header(admin_user.api_key))["ANTHROPIC_MODEL"]
        assert {option["backend"] for option in field["options"]} == {"onprem"}

    def test_a_hidden_model_can_be_the_default(self, client, test_user, settings_file):
        # e.g. a small model kept for background tasks: not in the lists,
        # but it answers by name.
        settings_file(_model_field(default="small-hidden"))
        routing = {**TEST_MODEL_ROUTING, "small-hidden": {**TEST_MODEL_ROUTING["test-llm"], "hidden": True}}
        with patch("app.core.config.get_model_routing_snapshot", return_value=routing):
            field = self._fields(client)["ANTHROPIC_MODEL"]
        assert field["default"] == "small-hidden"
        assert field["options"][0] == {"value": "small-hidden", "label": "small-hidden", "backend": "onprem"}
        assert "test-llm" in self._values(field)

    def test_no_models_no_model_fields(self, client, db_session, test_user):
        self._tier(db_session, test_user, False, False)
        with patch("app.core.config.get_model_routing_snapshot", return_value={}):
            fields = self._fields(client)
        assert not any(name in fields for name in MODEL_FIELDS)
        assert DISCOVERY in fields

    # ── What a file may say ──

    @pytest.mark.parametrize("field, message", [
        ({**_choice_field(), "description": ""}, "description"),
        ({k: v for k, v in _choice_field().items() if k != "description"}, "description"),
        (_choice_field("ANTHROPIC_AUTH_TOKEN"), "API key"),
        (_choice_field("ANTHROPIC_API_KEY"), "API key"),
        (_choice_field("not a name"), "environment variable name"),
        (_choice_field(type="text"), "type"),
        (_choice_field(default="9"), "not one of their options"),
        (_choice_field(default={"azure": "1"}), "no \"default\" for local accounts"),
        (_choice_field(default={"vip": "1"}), "keyed by"),
        (_choice_field(options=["1", "1"]), "twice"),
        ({k: v for k, v in _choice_field().items() if k != "options"}, "needs \"options\""),
        (_choice_field(defualt="1"), "unknown key"),
    ])
    def test_what_is_refused(self, field, message):
        import json

        from app.services import client_settings

        with pytest.raises(ValueError, match=message):
            client_settings.parse(json.dumps({"fields": [field]}))

    def test_a_variable_is_listed_once(self):
        import json

        from app.services import client_settings

        with pytest.raises(ValueError, match="listed twice"):
            client_settings.parse(json.dumps({"fields": [_choice_field(), _choice_field()]}))

    def test_a_key_is_never_offered(self, client, test_user):
        assert test_user.api_key not in client.get("/v1/settings", headers=auth_header()).text

    def test_read_only_and_no_database_read(self, client, test_user):
        for method in ("post", "put", "delete"):
            assert getattr(client, method)("/v1/settings", headers=auth_header()).status_code == 405
        from app.services import client_settings

        with patch("app.core.deps.engine", None), patch("app.services.client_rules.engine", None):
            assert client_settings.fields_for(test_user)

    def test_it_does_not_follow_the_client_checks(self, client, db_session, test_user):
        # A check's patch is what a notice says; setup has its own file.
        TestNotices._configure(self, db_session, AUTO, patch='{"ANTHROPIC_MODEL": "test-vlm", "EXTRA": "1"}')
        fields = self._fields(client)
        assert fields["ANTHROPIC_MODEL"]["default"] == "test-llm" and "EXTRA" not in fields


class TestClientSetupAdmin:
    """The admin panel's *Client setup* card: the same file, edited from the
    browser."""

    def _admin(self, admin_user) -> dict:
        return {**web_auth_header(sub=admin_user.username, scopes=["admin"]), "Accept": "application/json"}

    def _text(self, *fields: dict) -> str:
        import json

        return json.dumps({"fields": list(fields)}, indent=2)

    def test_the_card_has_a_form_over_the_same_text(self, client, admin_user):
        # The form editor writes into the one textarea the server validates;
        # model aliases are suggestions only (a datalist), never a whitelist.
        page = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        card = page.split('id="client-setup"')[1].split('<div data-panel="security">')[0]
        assert 'id="cs-editor"' in card and 'name="settings"' in card
        assert card.count("<textarea") == 1
        for alias in ("test-llm", "test-vlm", "azure-gpt-4", "bedrock-claude"):
            assert f'<option value="{alias}">' in card
        assert '<option value="test-embedding">' not in card  # chat models only

    def test_saving_writes_the_file_the_api_reads(self, client, admin_user, test_user, settings_file):
        text = self._text(_choice_field(), _model_field(default={"azure": "azure-gpt-4"}))
        resp = client.post("/admin/client-settings", data={"settings": text}, headers=self._admin(admin_user))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] and body["fields"] == 2 and body["customized"] and body["unknown_models"] == []
        assert settings_file.path.read_text(encoding="utf-8") == text + "\n"
        fields = client.get("/v1/settings", headers=auth_header()).json()["fields"]
        assert [field["name"] for field in fields] == ["SWITCH", "ANTHROPIC_MODEL"]
        # What each tier is offered, for the card.
        preview = {p["account"]: {f["name"]: f["default"] for f in p["fields"]} for p in body["preview"]}
        assert list(preview) == ["local", "azure", "aws", "both"]
        assert preview["local"]["ANTHROPIC_MODEL"] == "test-llm"
        assert preview["azure"]["ANTHROPIC_MODEL"] == "azure-gpt-4"

    def test_an_invalid_file_is_refused_and_nothing_is_written(self, client, admin_user, settings_file):
        settings_file(_choice_field())
        before = settings_file.path.read_text(encoding="utf-8")
        for text in ("{not json", self._text({**_choice_field(), "description": ""})):
            resp = client.post("/admin/client-settings", data={"settings": text}, headers=self._admin(admin_user))
            assert resp.status_code == 400 and resp.json()["detail"]
        assert settings_file.path.read_text(encoding="utf-8") == before

    def test_a_model_the_gateway_does_not_have_is_pointed_out(self, client, admin_user, settings_file):
        text = self._text(_model_field(default="typo-model", options=["test-llm", "gone-model"]))
        body = client.post("/admin/client-settings", data={"settings": text}, headers=self._admin(admin_user)).json()
        assert body["unknown_models"] == ["gone-model", "typo-model"]

    def test_a_text_is_checked_without_being_saved(self, client, admin_user, settings_file):
        # The card's live view while the admin edits: what the text would
        # offer each tier, from the same validator, and nothing is written.
        text = self._text(_choice_field(), _model_field(default={"azure": "azure-gpt-4"}, options=["test-llm", "azure-gpt-4", "gone-model"]))
        resp = client.post("/admin/client-settings/check", data={"settings": text}, headers=self._admin(admin_user))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["fields"] == 2 and body["names"] == ["SWITCH", "ANTHROPIC_MODEL"]
        assert body["unknown_models"] == ["gone-model"]
        offered = {p["account"]: {f["name"]: f for f in p["fields"]} for p in body["preview"]}
        assert offered["azure"]["ANTHROPIC_MODEL"]["default"] == "azure-gpt-4"
        assert [o["value"] for o in offered["local"]["ANTHROPIC_MODEL"]["options"]] == ["test-llm"]
        bad = client.post("/admin/client-settings/check", data={"settings": "{not json"}, headers=self._admin(admin_user))
        assert bad.status_code == 400 and bad.json()["detail"]
        assert not settings_file.path.exists()
        # What is in force is untouched by a check.
        assert client.get("/v1/settings", headers=auth_header()).json()["fields"][0]["name"] != "SWITCH"

    def test_reset_goes_back_to_the_shipped_example(self, client, admin_user, test_user, settings_file):
        settings_file(_choice_field())
        body = client.post("/admin/client-settings/reset", headers=self._admin(admin_user)).json()
        assert body["ok"] and not body["customized"]
        assert not settings_file.path.exists()
        names = [f["name"] for f in client.get("/v1/settings", headers=auth_header()).json()["fields"]]
        assert names[:3] == MODEL_FIELDS

    def test_only_an_admin(self, client, test_user, settings_file):
        headers = {**web_auth_header(sub=test_user.username), "Accept": "application/json"}
        for path in ("/admin/client-settings", "/admin/client-settings/reset", "/admin/client-settings/check"):
            assert client.post(path, data={"settings": self._text(_choice_field())}, headers=headers).status_code == 403
        assert not settings_file.path.exists()

    def test_the_card_shows_the_file_in_force(self, client, admin_user, settings_file):
        settings_file(_choice_field("MY_OWN_SWITCH"))
        page = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        card = page[page.index('id="client-setup"'):]
        assert "MY_OWN_SWITCH" in card[:card.index("</form>")]
        assert str(settings_file.path) in card

    def test_a_save_is_in_the_audit_log(self, client, db_session, admin_user, settings_file):
        from app.models.schema import AuditLog

        client.post("/admin/client-settings", data={"settings": self._text(_choice_field())},
                    headers=self._admin(admin_user))
        rows = [r for r in db_session.exec(select(AuditLog)).all() if r.route == "/admin/client-settings"]
        assert len(rows) == 1 and rows[0].actor == admin_user.username and rows[0].status == 200
        assert "SWITCH" in (rows[0].detail or "")


def _jwt() -> str:
    from tests.conftest import _make_test_jwt

    return _make_test_jwt(sub="testuser")
