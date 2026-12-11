"""The admin's *Status* tab (``app/services/system_status.py``): everything
the gateway depends on and whether each looks right, and the two things a
worker remembers for it besides Keycloak's (``tests/test_keycloak_status.py``):
how its last request to each backend went (``billing.outcomes``) and its last
call to the guard model (``guardrail.last_call``).

The tab shows what the gateway already knows. Opening it asks no downstream
anything."""

from __future__ import annotations

import asyncio
import importlib
import json
import pkgutil
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import text

from app.models.schema import ClientMailLog, ScheduledJob, StatusProbe, UsageLog
from app.services import billing, guardrail, system_status
from app.services.scheduler import Job
from tests.conftest import auth_header, earlier_today, make_httpx_response, web_auth_header


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _nothing_seen_yet(monkeypatch):
    """What a worker remembers is per process: every test starts with none."""
    billing.reset_outcomes()
    monkeypatch.setattr(guardrail, "_last_call", None)
    yield
    billing.reset_outcomes()


def _probe(ok: bool, detail: str, s_ago: float = 120.0) -> dict:
    """A result of the background status check, as ``status_probe.fresh_results`` gives it."""
    return {"ok": ok, "detail": detail, "checked": "2026-12-11 14:30",
            "since": "2026-12-11 09:00" if ok else "2026-12-11 14:05", "s_ago": s_ago}


def _row(card: dict, row_id: str) -> dict:
    return next(row for row in card["rows"] if row["id"] == row_id)


def _card(view: dict, card_id: str) -> dict:
    return next(card for card in view["cards"] if card["id"] == card_id)


def _admin() -> dict:
    return web_auth_header(sub="admin", scopes=["admin"])


def _panel(body: str) -> str:
    return body[body.index('data-panel="status"'):body.index('data-panel="users"')]


# ---------------------------------------------------------------------------
# What a worker remembers
# ---------------------------------------------------------------------------

class TestOutcomes:
    def test_nothing_seen_yet(self):
        assert set(billing.outcomes()) == {"vllm", "azure", "bedrock"}
        assert billing.outcomes()["azure"] == {"served_s_ago": None, "failed_s_ago": None, "status": 0, "kind": ""}

    def test_a_failure_is_shown_only_while_it_is_the_newest(self):
        billing._note_failed("azure", 502, httpx.ConnectError("refused by 10.0.0.7"))
        seen = billing.outcomes()["azure"]
        assert seen["failed_s_ago"] is not None and seen["status"] == 502 and seen["kind"] == "ConnectError"
        billing._note_served("azure")
        seen = billing.outcomes()["azure"]
        assert seen["failed_s_ago"] is None and seen["served_s_ago"] is not None and seen["kind"] == ""

    def test_the_failure_is_a_type_never_a_text(self):
        billing._note_failed("bedrock", 502, httpx.ConnectError("https://bedrock.internal.example/secret-path"))
        billing._note_failed("azure", 400, "The deployment gpt-internal at https://azure.internal.example refused")
        said = json.dumps(billing.outcomes())
        assert "internal.example" not in said and "secret-path" not in said
        # A downstream that answered with an error leaves its status and no kind.
        assert billing.outcomes()["azure"]["kind"] == "" and billing.outcomes()["azure"]["status"] == 400

    def test_a_backend_it_does_not_know_and_a_broken_value_are_ignored(self):
        billing._note_served("somewhere")
        billing._note_failed("somewhere", 502, None)
        billing._note_failed("azure", "not a number", None)   # never raises
        assert set(billing.outcomes()) == {"vllm", "azure", "bedrock"}

    def test_a_request_that_failed_and_one_that_was_served(self, client):
        client.__httpx_mock__.post = AsyncMock(side_effect=httpx.ReadTimeout(""))
        body = {"model": "azure-gpt-4", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
        assert client.post("/azure/v1/messages", json=body, headers=auth_header()).status_code == 502
        seen = billing.outcomes()
        assert seen["azure"]["kind"] == "ReadTimeout" and seen["azure"]["status"] == 502
        assert seen["bedrock"]["failed_s_ago"] is None and seen["vllm"]["failed_s_ago"] is None
        client.__httpx_mock__.post = AsyncMock(return_value=make_httpx_response(200, {
            "id": "chatcmpl-1", "object": "chat.completion", "model": "real-llm-v1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }))
        resp = client.post("/v1/chat/completions", headers=auth_header(),
                           json={"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]})
        assert resp.status_code == 200
        assert billing.outcomes()["vllm"]["served_s_ago"] is not None


def _guard(reply=None, side_effect=None) -> AsyncMock:
    guard = AsyncMock(spec=httpx.AsyncClient)
    guard.post = AsyncMock(side_effect=side_effect) if side_effect is not None else AsyncMock(return_value=reply)
    return guard


def _guard_settings() -> dict:
    return {
        "enabled": True, "active": True, "base_url": "http://guard:8000/v1", "model": "guard-4b", "api_key": "gk-secret",
        "action": "monitor", "timeout_s": 2.0, "threshold": "unsafe", "categories": {},
    }


def _guard_call(guard) -> None:
    with patch("app.services.guardrail.get_guardrail_client", return_value=guard):
        asyncio.run(guardrail.evaluate(_guard_settings(), "the screened text"))


class TestGuardCall:
    def test_none_yet(self):
        assert guardrail.last_call() == {"s_ago": None, "judged": False, "status": "", "detail": ""}

    def test_a_verdict(self):
        _guard_call(_guard(make_httpx_response(200, {
            "choices": [{"message": {"role": "assistant", "content": "Safety: Safe\nCategories: None"}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
        })))
        last = guardrail.last_call()
        assert last["judged"] is True and last["s_ago"] is not None and last["detail"] == ""

    def test_a_guard_that_is_not_reached(self):
        _guard_call(_guard(side_effect=httpx.ConnectError("no route to guard.internal.example")))
        last = guardrail.last_call()
        assert last["judged"] is False and last["status"] == "error" and last["detail"] == "ConnectError"

    def test_a_reply_that_is_no_verdict_keeps_none_of_its_text(self):
        _guard_call(_guard(make_httpx_response(200, {
            "choices": [{"message": {"role": "assistant", "content": "I refuse: the screened text was about X"}}],
        })))
        last = guardrail.last_call()
        assert last["judged"] is False and last["status"] == "parse_error" and last["detail"] == ""


# ---------------------------------------------------------------------------
# The cards
# ---------------------------------------------------------------------------

_ROUTES = {
    "llm-a": {"base_url": "http://gpu-1:8000/v1", "type": "llm"},
    "llm-b": {"base_url": "http://gpu-1:8000/v1", "type": "llm"},
    "vlm-a": {"base_url": "http://gpu-2:8000/v1", "type": "vlm"},
    "emb-a": {"base_url": "http://gpu-3:8000/v1", "type": "embedding"},
}


class TestServers:
    def _card(self, db_session, health, load=None):
        with (
            patch.object(system_status.config, "get_model_routing_snapshot", return_value=_ROUTES),
            patch.object(system_status.server_state, "all_health", return_value=health),
            patch.object(system_status.server_state, "get_metrics", side_effect=lambda url: (load or {}).get(url)),
        ):
            return system_status.servers_card(db_session, {})

    def test_a_row_per_server_not_per_model(self, db_session):
        card = self._card(db_session, {})
        assert [row["name"] for row in card["rows"]] == [
            "http://gpu-1:8000/v1", "http://gpu-2:8000/v1", "http://gpu-3:8000/v1",
        ]
        assert "llm-a, llm-b" in card["rows"][0]["lines"][0]
        # This worker has not checked any yet: not the same as up.
        assert {row["state"] for row in card["rows"]} == {"idle"}

    def test_up_with_its_load_and_down(self, db_session):
        card = self._card(
            db_session,
            {"http://gpu-1:8000/v1": True, "http://gpu-2:8000/v1": False, "http://gpu-3:8000/v1": True},
            {"http://gpu-1:8000/v1": {"running": 3, "waiting": 7}},
        )
        up, down, unmeasured = card["rows"]
        assert up["state"] == "ok" and "3 running, 7 waiting." in up["lines"]
        assert down["state"] == "attention" and down["label"] == "Down"
        assert unmeasured["state"] == "ok" and "load is not known" in unmeasured["lines"][-1]
        # A down server is already under Needs attention by its models.
        assert all(row["problems"] == [] for row in card["rows"])

    def test_no_on_prem_model(self, db_session):
        with patch.object(system_status.config, "get_model_routing_snapshot", return_value={}):
            card = system_status.servers_card(db_session, {})
        assert card["rows"] == [] and card["empty"]


class TestCloud:
    def _card(self, db_session, azure=None, bedrock=None):
        with (
            patch.object(system_status.config, "get_azure_models_snapshot", return_value=azure or {}),
            patch.object(system_status.config, "get_bedrock_models_snapshot", return_value=bedrock or {}),
        ):
            return system_status.cloud_card(db_session, {})

    def test_not_configured(self, db_session):
        card = self._card(db_session)
        assert [(row["id"], row["state"]) for row in card["rows"]] == [("azure", "off"), ("bedrock", "off")]

    def test_configured_and_nothing_seen_today_is_not_working(self, db_session):
        row = _row(self._card(db_session, azure={"gpt": {}, "gpt-mini": {}}), "azure")
        assert row["state"] == "idle" and "2 models configured." in row["lines"]

    def test_served_today_by_any_worker(self, db_session, test_user):
        db_session.add(UsageLog(user_id=test_user.id, model="gpt", backend="azure", created_at=earlier_today()))
        db_session.add(UsageLog(user_id=test_user.id, model="gpt", backend="azure", created_at=earlier_today(2)))
        # Yesterday's is not today's.
        db_session.add(UsageLog(user_id=test_user.id, model="claude", backend="bedrock",
                                created_at=_utcnow() - timedelta(days=2)))
        db_session.commit()
        card = self._card(db_session, azure={"gpt": {}}, bedrock={"claude": {}})
        assert _row(card, "azure")["state"] == "ok" and "2 requests served today" in _row(card, "azure")["lines"][1]
        assert _row(card, "bedrock")["state"] == "idle"

    def test_a_connection_that_failed_or_a_5xx_is_the_backend(self, db_session):
        billing._note_failed("azure", 502, httpx.ConnectTimeout(""))
        billing._note_failed("bedrock", 503, "ServiceUnavailableException")
        card = self._card(db_session, azure={"gpt": {}}, bedrock={"claude": {}})
        assert _row(card, "azure")["state"] == "attention" and "502: ConnectTimeout" in _row(card, "azure")["lines"][-1]
        assert _row(card, "bedrock")["state"] == "attention" and "HTTP 503" in _row(card, "bedrock")["lines"][-1]
        # What one worker saw stays in its row.
        assert all(row["problems"] == [] for row in card["rows"])

    def test_a_request_the_service_refused_is_not(self, db_session):
        billing._note_served("azure")
        billing._note_failed("azure", 429, "rate limited")
        row = _row(self._card(db_session, azure={"gpt": {}}), "azure")
        assert row["state"] == "ok" and "HTTP 429" in row["lines"][-1] and "not the connection" in row["lines"][-1]

    def _checked(self, db_session, **probes):
        with (
            patch.object(system_status.config, "get_azure_models_snapshot", return_value={"gpt": {}}),
            patch.object(system_status.config, "get_bedrock_models_snapshot", return_value={"claude": {}}),
        ):
            return system_status.cloud_card(db_session, {"probes": probes})

    def test_an_azure_endpoint_the_status_check_reached_is_working(self, db_session):
        card = self._checked(db_session, **{"azure:a.openai.azure.com": _probe(True, "answered, key accepted")})
        row = _row(card, "azure")
        # No request today, and green all the same.
        assert row["state"] == "ok" and "a.openai.azure.com: answered, key accepted" in row["lines"][-1]
        # Bedrock is not asked: it stays what the requests show.
        assert _row(card, "bedrock")["state"] == "idle"

    def test_an_azure_endpoint_that_does_not_answer_is_for_needs_attention(self, db_session, test_user):
        db_session.add(UsageLog(user_id=test_user.id, model="gpt", backend="azure", created_at=earlier_today()))
        db_session.commit()
        card = self._checked(db_session, **{
            "azure:a.openai.azure.com": _probe(True, "answered, key accepted"),
            "azure:b.openai.azure.com": _probe(False, "the key was refused (HTTP 401)"),
        })
        row = _row(card, "azure")
        assert row["state"] == "attention" and row["label"] == "Not answering"
        assert row["problems"] == [
            "Azure OpenAI (b.openai.azure.com) is not answering since 2026-12-11 14:05: the key was refused (HTTP 401)"
        ]

    def test_a_failed_request_is_still_shown_beside_a_check_that_worked(self, db_session):
        # The model list answering does not prove inference does.
        billing._note_failed("azure", 502, httpx.ReadTimeout(""))
        row = _row(self._checked(db_session, **{"azure:a.openai.azure.com": _probe(True, "answered, key accepted")}), "azure")
        assert row["state"] == "attention" and row["label"] == "Last request failed" and row["problems"] == []

    def test_served_again_after_a_failure(self, db_session):
        billing._note_failed("azure", 502, httpx.ConnectTimeout(""))
        billing._note_served("azure")
        assert _row(self._card(db_session, azure={"gpt": {}}), "azure")["state"] == "ok"


@pytest.fixture()
def alembic_version(db_session):
    """The table alembic keeps its revision in (the tests' database is made
    from the models, so it has none)."""
    db_session.exec(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
    db_session.commit()

    def put(*revisions: str) -> None:
        db_session.exec(text("DELETE FROM alembic_version"))
        for revision in revisions:
            db_session.exec(text("INSERT INTO alembic_version (version_num) VALUES (:r)").bindparams(r=revision))
        db_session.commit()

    yield put
    db_session.exec(text("DROP TABLE IF EXISTS alembic_version"))
    db_session.commit()


class TestDatabase:
    def test_the_connection(self, db_session):
        row = _row(system_status.database_card(db_session, {}), "db-connection")
        assert row["state"] == "ok" and "this page was read from it" in row["lines"][0]

    def test_a_pool_nearly_full(self, db_session):
        class Pool:
            _max_overflow = 10

            def checkedout(self):
                return 13

            def size(self):
                return 5

        class Engine:
            pool = Pool()

            class dialect:
                name = "postgresql"

        with patch.object(system_status, "_engine_of", return_value=Engine()):
            row = system_status._connection_row(db_session)
        assert row["state"] == "attention" and "13 of its 15 connections" in row["lines"][1]
        # One worker's pool: not for Needs attention.
        assert row["problems"] == []

    def test_a_database_alembic_did_not_make(self, db_session):
        row = _row(system_status.database_card(db_session, {}), "db-schema")
        assert row["state"] == "idle" and row["problems"] == []

    def test_the_code_ships_one_newest_migration(self):
        heads, known = system_status._revisions_of_the_code()
        assert len(heads) == 1 and heads <= known and len(known) > 20

    def test_up_to_date(self, db_session, alembic_version):
        heads, _ = system_status._revisions_of_the_code()
        alembic_version(*heads)
        row = _row(system_status.database_card(db_session, {}), "db-schema")
        assert row["state"] == "ok" and row["problems"] == []

    def test_behind_the_code(self, db_session, alembic_version):
        heads, known = system_status._revisions_of_the_code()
        older = sorted(known - heads)[0]
        alembic_version(older)
        row = _row(system_status.database_card(db_session, {}), "db-schema")
        assert row["state"] == "attention" and row["label"] == "Behind the code" and "alembic upgrade head" in row["lines"][0]
        # The same on every worker: for Needs attention.
        assert row["problems"] == [f"The database schema is behind the running code (at {older}): run alembic upgrade head"]

    def test_newer_than_the_code(self, db_session, alembic_version):
        alembic_version("ffffffffffff")
        row = _row(system_status.database_card(db_session, {}), "db-schema")
        assert row["state"] == "attention" and row["label"] == "Newer than the code" and len(row["problems"]) == 1

    def test_a_schema_that_cannot_be_read_leaves_the_page_its_transaction(self, db_session, test_user):
        system_status.database_card(db_session, {})   # no alembic_version: the read failed, on its own connection
        assert db_session.get(type(test_user), test_user.id) is not None


def _job(name: str, interval: float = 3600.0) -> Job:
    return Job(name=name, interval=lambda: interval, run=lambda session: "")


class TestJobs:
    def test_the_card_knows_every_job_the_gateway_has(self):
        import app.services as services

        found = set()
        for module in pkgutil.iter_modules(services.__path__):
            for value in vars(importlib.import_module(f"app.services.{module.name}")).values():
                if isinstance(value, Job):
                    found.add(value.name)
        assert found and found == {job.name for job in system_status.jobs()}
        # And a name to show for each.
        assert found == set(system_status._JOB_LABELS)

    def _row(self, db_session, job: Job, **record) -> dict:
        if record:
            db_session.merge(ScheduledJob(name=job.name, **record))
            db_session.commit()
        return system_status._job_row(db_session, job, _utcnow())

    def test_off(self, db_session):
        assert self._row(db_session, _job("anomaly_scan", 0))["state"] == "off"

    def test_on_and_not_run_yet(self, db_session):
        row = self._row(db_session, _job("anomaly_scan"))
        assert row["state"] == "idle" and row["name"] == "Anomaly scan" and "Due every 1 h." in row["lines"]

    def test_a_run_that_ended_well(self, db_session):
        now = _utcnow()
        row = self._row(db_session, _job("anomaly_scan"), last_started_at=now - timedelta(minutes=20),
                        last_finished_at=now - timedelta(minutes=19), last_status="ok", last_detail="3 findings")
        assert row["state"] == "ok" and row["lines"][-1].endswith(": 3 findings") and row["problems"] == []

    def test_a_run_that_failed_is_for_needs_attention(self, db_session):
        now = _utcnow()
        row = self._row(db_session, _job("anomaly_scan"), last_started_at=now - timedelta(minutes=20),
                        last_finished_at=now - timedelta(minutes=19), last_status="error", last_detail="OperationalError: boom")
        assert row["state"] == "attention" and "OperationalError: boom" in row["lines"][-1]
        assert len(row["problems"]) == 1 and row["problems"][0].startswith("Background job 'Anomaly scan' failed at ")

    def test_a_failed_check_the_page_already_names_is_not_said_twice(self, db_session):
        now = _utcnow()
        for name in ("offboarding", "unused_keys"):
            row = self._row(db_session, _job(name), last_started_at=now - timedelta(minutes=5),
                            last_finished_at=now - timedelta(minutes=5), last_status="error", last_detail="401")
            assert row["state"] == "attention" and row["problems"] == []

    def test_a_job_nobody_runs_any_more(self, db_session):
        now = _utcnow()
        job = _job("anomaly_scan")
        # Twice its interval is a slow hour, not a stopped loop.
        row = self._row(db_session, job, last_started_at=now - timedelta(hours=2), last_status="ok")
        assert row["state"] == "ok"
        row = self._row(db_session, job, last_started_at=now - timedelta(hours=4), last_status="ok")
        assert row["state"] == "attention" and row["label"] == "Not running" and len(row["problems"]) == 1
        # A stopped leaver check is said here: the page's own notice is about its last result.
        row = self._row(db_session, _job("offboarding"), last_started_at=now - timedelta(hours=4), last_status="ok")
        assert len(row["problems"]) == 1

    def test_a_job_that_runs_every_few_seconds_is_given_time(self, db_session):
        now = _utcnow()
        job = _job("cloud_overflow", 30.0)
        assert self._row(db_session, job, last_started_at=now - timedelta(minutes=10), last_status="ok")["state"] == "ok"
        assert self._row(db_session, job, last_started_at=now - timedelta(minutes=20), last_status="ok")["state"] == "attention"

    def test_the_detail_is_cut(self, db_session):
        now = _utcnow()
        row = self._row(db_session, _job("anomaly_scan"), last_started_at=now, last_status="error", last_detail="x" * 900)
        assert len(row["lines"][-1]) < 300

    def _rollup(self, db_session, pending: list[date], interval: float = 600.0, through: date | None = None) -> dict:
        with (
            patch.object(system_status.usage_rollup, "interval_seconds", return_value=interval),
            patch.object(system_status.usage_rollup, "rolled_through", return_value=through),
            patch.object(system_status.usage_rollup, "pending_days", return_value=pending),
        ):
            return system_status._rollup_row(db_session)

    def test_the_rollup(self, db_session):
        row = self._rollup(db_session, [], through=date(2026, 12, 10))
        assert row["state"] == "ok" and "Rolled up through 2026-12-10." in row["lines"]
        # One closed day waiting is ordinary: a day is rolled 15 minutes after it ends.
        assert self._rollup(db_session, [date(2026, 12, 10)])["state"] == "ok"
        row = self._rollup(db_session, [date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)])
        assert row["state"] == "attention" and row["problems"] == ["The daily usage rollup is 3 days behind"]
        row = self._rollup(db_session, [date(2026, 12, 8), date(2026, 12, 9)], interval=0)
        assert row["state"] == "off" and row["problems"] == []

    def test_the_card_with_a_real_database(self, db_session):
        card = system_status.jobs_card(db_session, {})
        assert [row["id"] for row in card["rows"]] == ["job-usage-rollup"] + [f"job-{job.name}" for job in system_status.jobs()]
        # The leaver check and the unused-key check are off in the tests.
        assert _row(card, "job-offboarding")["state"] == "off" and _row(card, "job-unused_keys")["state"] == "off"


_MAIL_ON = {"enabled": True, "missing": [], "server": "mail.example.com", "sender": "gateway@example.com"}


class TestServices:
    def test_langfuse(self, monkeypatch):
        for name in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            monkeypatch.delenv(name, raising=False)
        assert system_status._langfuse_row()["state"] == "off"
        monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example.com")
        row = system_status._langfuse_row()
        assert row["state"] == "attention" and "LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY" in row["lines"][0]
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-1")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-very-secret")
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1")
        row = system_status._langfuse_row()
        # On is not "arriving": the gateway cannot say that from here.
        assert row["state"] == "idle" and "https://langfuse.example.com" in row["lines"][0]
        assert "sk-lf-very-secret" not in json.dumps(row) and "pk-lf-1" not in json.dumps(row)

    def test_langfuse_by_the_status_check(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example.com")
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-1")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-very-secret")
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1")
        row = system_status._langfuse_row(_probe(True, "answered, key pair accepted"))
        assert row["state"] == "ok" and row["label"] == "Answering" and row["problems"] == []
        # Still not a promise that every record arrives.
        assert "not seen from here" in row["lines"][-1]
        row = system_status._langfuse_row(_probe(False, "not reached (ConnectTimeout)"))
        assert row["state"] == "attention" and row["label"] == "Not answering"
        assert row["problems"] == ["Langfuse is not answering since 2026-12-11 14:05: not reached (ConnectTimeout)"]

    def _mail(self, db_session, status=None, *sent: tuple[bool, str]) -> dict:
        for minutes, (ok, error) in enumerate(reversed(sent)):
            db_session.add(ClientMailLog(
                created_at=_utcnow() - timedelta(minutes=len(sent) - minutes), username="someone",
                address="someone@example.com", subject="s", rule_ids="CC001", kind="requested", ok=ok, error=error, actor="",
            ))
        db_session.commit()
        with patch.object(system_status.mailer, "status", return_value=status or _MAIL_ON):
            return system_status._mail_row(db_session)

    def test_mail_not_configured_and_half_configured(self, db_session):
        every = ["EXCHANGE_SERVER", "EXCHANGE_USER", "EXCHANGE_PASSWORD", "EXCHANGE_EMAIL", "COMPANY_EMAIL_DOMAIN"]
        assert self._mail(db_session, {"enabled": False, "missing": every})["state"] == "off"
        row = self._mail(db_session, {"enabled": False, "missing": ["EXCHANGE_PASSWORD"]})
        assert row["state"] == "attention" and "EXCHANGE_PASSWORD" in row["lines"][0]

    def test_mail_on_and_nothing_sent_yet(self, db_session):
        assert self._mail(db_session)["state"] == "idle"

    def test_the_last_mail_sent(self, db_session):
        row = self._mail(db_session, None, (True, ""), (False, "ErrorNonExistentMailbox"))
        assert row["state"] == "ok" and row["problems"] == []

    def test_one_mail_that_failed_is_not_the_mail_server(self, db_session):
        row = self._mail(db_session, None, (False, "ErrorNonExistentMailbox"), (True, ""), (True, ""))
        assert row["state"] == "attention" and "ErrorNonExistentMailbox" in row["lines"][-1] and row["problems"] == []

    def test_several_in_a_row_are(self, db_session):
        row = self._mail(db_session, None, (False, "TransportError"), (False, "TransportError"), (False, "TransportError"))
        assert row["state"] == "attention" and row["problems"] == ["The last 3 mails were not sent: see Clients → Mail log"]

    def test_guardrail(self):
        with patch.object(system_status.config, "get_guardrail_settings", return_value={"enabled": False, "active": False}):
            assert system_status._guardrail_row()["state"] == "off"
        on = {"enabled": True, "active": True, "action": "monitor", "model": "guard-4b", "api_key": "gk-secret"}
        with patch.object(system_status.config, "get_guardrail_settings", return_value=on):
            assert system_status._guardrail_row()["state"] == "idle"
            _guard_call(_guard(side_effect=httpx.ConnectError("x")))
            row = system_status._guardrail_row()
            assert row["state"] == "attention" and "error: ConnectError" in row["lines"][-1] and "fails open" in row["lines"][-1]
            assert "gk-secret" not in json.dumps(row)
            _guard_call(_guard(make_httpx_response(200, {
                "choices": [{"message": {"role": "assistant", "content": "Safety: Unsafe\nCategories: Violent"}}],
            })))
            # An unsafe verdict is the guard working.
            assert system_status._guardrail_row()["state"] == "ok"

    def test_the_guard_model_by_the_status_check(self):
        on = {"enabled": True, "active": True, "action": "monitor", "model": "guard-4b"}
        with patch.object(system_status.config, "get_guardrail_settings", return_value=on):
            # This worker has screened nothing yet, and the guard is known to be there.
            row = system_status._guardrail_row(_probe(True, "answered, and serves the guard model"))
            assert row["state"] == "ok" and row["label"] == "Answering"
            row = system_status._guardrail_row(_probe(False, "not reached (ConnectError)"))
            assert row["state"] == "attention" and len(row["problems"]) == 1 and "fails open" in " ".join(row["lines"])
            # This worker's own call that got no verdict stays its own news.
            _guard_call(_guard(side_effect=httpx.ReadTimeout("")))
            row = system_status._guardrail_row(_probe(True, "answered, and serves the guard model"))
            assert row["state"] == "attention" and row["label"] == "Guard not judging" and row["problems"] == []

    def test_the_config_file(self, tmp_path):
        real = tmp_path / "config.toml"
        with patch.object(system_status.config, "_active_config_path", return_value=real):
            assert system_status._config_row()["state"] == "ok"
        with patch.object(system_status.config, "_active_config_path", return_value=system_status.config._EXAMPLE_CONFIG_PATH):
            row = system_status._config_row()
        assert row["state"] == "attention" and row["label"] == "The example file" and row["problems"] == []

    def test_the_client_settings_file(self):
        row = system_status._client_settings_row()
        assert row["state"] == "ok" and row["label"] == "The example file"
        broken = {"error": "line 3: a field without a description", "fields": 4, "customized": True, "path": "/x"}
        with patch.object(system_status.client_settings, "status", return_value=broken):
            row = system_status._client_settings_row()
        assert row["state"] == "attention" and "line 3" in row["lines"][0] and len(row["problems"]) == 1

    def test_metrics(self):
        with patch.object(system_status.metrics, "enabled", return_value=False):
            assert system_status._metrics_row()["state"] == "off"
        with patch.object(system_status.metrics, "enabled", return_value=True):
            assert system_status._metrics_row()["state"] == "ok"


# ---------------------------------------------------------------------------
# MCP data sources
# ---------------------------------------------------------------------------

_MCP_SERVERS = '''
[servers.app-a]
url = "https://app-a.internal.test/mcp"
audience = "app-a"

[servers.app-off]
url = "https://app-off.internal.test/mcp"
audience = "app-off"
roles = ["viewer"]
enabled = false
'''


@pytest.fixture
def mcp_on(monkeypatch, tmp_path):
    """The MCP gateway served, with one server in use and one switched off.
    Yields the registry file's path."""
    from app.services import mcp_servers

    monkeypatch.setenv("SSO_PROVIDER", "keycloak")
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://sso.example.com/realms/company")
    monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
    path = tmp_path / "mcp_servers.toml"
    path.write_text(_MCP_SERVERS, encoding="utf-8")
    with patch.object(mcp_servers, "SERVERS_PATH", path):
        mcp_servers.reset_cache()
        yield path
    mcp_servers.reset_cache()


def _mcp_known(title: str = "App A 知識庫", description: str = "客戶與訂單。", dropped: int = 0) -> None:
    """This worker has read app-a's tools."""
    import time

    from app.services import mcp_downstream

    tool = mcp_downstream.RemoteTool("search_orders", "Search", "Find orders", {"type": "object"}, True)
    mcp_downstream._catalogs["app-a"] = mcp_downstream.Catalog(
        key=("https://app-a.internal.test/mcp", "app-a"), tools=(tool, tool), title=title, description=description,
        fetched_at=time.monotonic() - 120, dropped=dropped,
    )
    mcp_downstream._state("app-a").last_fetch = (time.monotonic() - 120, "")


def _mcp_called(kind: str) -> None:
    import time

    from app.services import mcp_downstream

    mcp_downstream._state("app-a").last_call = (time.monotonic() - 30, kind)


class TestMcpSources:
    def _rows(self, probes: dict | None = None) -> dict:
        return {row["id"]: row for row in system_status.mcp_card(None, {"probes": probes or {}})["rows"]}

    def test_no_file_is_no_server(self):
        (row,) = self._rows().values()
        assert row["id"] == "mcp-registry" and row["state"] == "off" and row["label"] == "No file"
        assert "mcp_servers.toml.example" in row["lines"][0] and row["problems"] == []

    def test_registered_but_the_mcp_gateway_is_not_served(self, mcp_on, monkeypatch):
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "")
        (row,) = self._rows().values()     # no row per server: nothing is forwarded
        assert row["state"] == "off" and row["label"] == "Not in use" and "2 servers registered, 1 in use" in row["lines"][0]

    def test_a_row_per_server_and_what_is_registered_of_it(self, mcp_on):
        rows = self._rows()
        assert list(rows) == ["mcp-registry", "mcp:app-a", "mcp:app-off"]
        assert rows["mcp-registry"]["state"] == "ok" and "2 servers registered, 1 in use" in rows["mcp-registry"]["lines"][0]
        used, off = rows["mcp:app-a"], rows["mcp:app-off"]
        # On, and nothing has used it yet: not "working".
        assert used["state"] == "idle" and used["label"] == "On, not used yet"
        assert "any role of the Keycloak client app-a" in used["lines"][0]
        assert off["state"] == "off" and "one of the roles viewer" in off["lines"][0]

    def test_the_status_check_answered(self, mcp_on):
        row = self._rows({"mcp:app-a": _probe(True, "answered, and asks for a token (HTTP 401)")})["mcp:app-a"]
        assert row["state"] == "ok" and row["label"] == "Answering"
        said = " ".join(row["lines"])
        assert "asks for a token" in said and "the script proves the whole path" in said

    def test_a_server_that_does_not_answer_is_for_needs_attention(self, mcp_on, db_session):
        probes = {"mcp:app-a": _probe(False, "not reached (ConnectError)")}
        with patch.object(system_status.status_probe, "fresh_results", return_value=probes):
            view = system_status.build(db_session, {}, cards_of=system_status.MCP_CARDS)
        row = _row(_card(view, "status-mcp"), "mcp:app-a")
        assert row["state"] == "attention" and row["label"] == "Not answering"
        assert [p for p in view["problems"] if p["card"] == "status-mcp"] == [
            {"card": "status-mcp", "text": "The MCP server app-a is not answering since 2026-12-11 14:05: not reached (ConnectError)"},
        ]

    def test_what_this_worker_knows_of_its_tools(self, mcp_on):
        _mcp_known(dropped=3)
        _mcp_called("")
        row = self._rows()["mcp:app-a"]
        said = " ".join(row["lines"])
        assert row["state"] == "ok" and row["label"] == "Working"
        assert "knows 2 of its tools" in said and "3 it lists were left out" in said
        # The line a model reads, so an admin sees what the server wrote.
        assert "“app-a: App A 知識庫. 客戶與訂單。”" in said
        assert "last call went through" in said and row["problems"] == []

    def test_a_server_that_says_nothing_of_itself_is_pointed_out(self, mcp_on):
        _mcp_known(title="", description="")
        assert "a model has only its id to go by" in " ".join(self._rows()["mcp:app-a"]["lines"])

    @pytest.mark.parametrize("kind, said", [
        ("timeout", "did not answer in time"), ("event_stream", "one JSON body"),
        ("unauthorized", "refused the exchanged token"), ("bad_status", "is the address its MCP endpoint"),
    ])
    def test_a_failed_call_is_this_workers_to_look_at(self, mcp_on, kind, said):
        _mcp_known()
        _mcp_called(kind)
        row = self._rows({"mcp:app-a": _probe(True, "answered")})["mcp:app-a"]
        assert row["state"] == "attention" and row["label"] == "Failing" and said in " ".join(row["lines"])
        assert row["problems"] == []     # one worker's view is not for Needs attention

    def test_a_refusal_of_one_request_is_a_server_that_answers(self, mcp_on):
        _mcp_known()
        _mcp_called("rpc_error")
        assert self._rows()["mcp:app-a"]["state"] == "ok"

    def test_a_paused_server_says_so(self, mcp_on):
        import time

        from app.services import mcp_downstream

        _mcp_called("server_error")
        state = mcp_downstream._state("app-a")
        state.failures, state.paused_until = 5, time.monotonic() + 20
        row = self._rows()["mcp:app-a"]
        assert row["state"] == "attention" and row["label"] == "Paused"
        assert "5 failures in a row" in " ".join(row["lines"]) and "5xx" in " ".join(row["lines"])

    def test_tools_read_from_another_address_are_not_this_servers(self, mcp_on):
        _mcp_known()
        mcp_on.write_text(_MCP_SERVERS.replace("app-a.internal.test", "app-a2.internal.test"), encoding="utf-8")
        from app.services import mcp_servers
        mcp_servers.reset_cache()
        row = self._rows()["mcp:app-a"]
        assert row["state"] == "idle" and "knows" not in " ".join(row["lines"])

    def test_a_file_with_a_mistake_is_said_and_listed(self, mcp_on, db_session):
        from app.services import mcp_servers

        mcp_servers.load()
        mcp_on.write_text(_MCP_SERVERS.replace('audience = "app-a"', 'audience = "app-a"\nrole = ["viewer"]'), encoding="utf-8")
        mcp_servers.reset_cache()
        view = system_status.build(db_session, {}, cards_of=system_status.MCP_CARDS)
        row = _row(_card(view, "status-mcp"), "mcp-registry")
        assert row["state"] == "attention" and "unknown key role" in row["lines"][0]
        assert any("mcp_servers.toml cannot be read" in p["text"] for p in view["problems"])

    def test_what_a_server_says_of_itself_is_escaped_on_the_page(self, client, mcp_on):
        _mcp_known(title="<script>alert(1)</script>", description='"><img src=x onerror=alert(2)>')
        # The MCP gateway's own panel, not the Status tab of /admin.
        assert 'id="status-mcp"' not in client.get("/admin", headers=_admin()).text
        panel = client.get("/admin/mcp", headers=_admin()).text
        assert 'id="status-mcp"' in panel and "&lt;script&gt;alert(1)&lt;/script&gt;" in panel
        assert "<script>alert(1)</script>" not in panel and "<img src=x" not in panel
        assert "/admin/guide#mcp-data-sources" in panel
        # Where a server's proof from end to end is: the preflight, for this server.
        assert "scripts/mcp_preflight.py --token FILE --source app-a" in panel

    def test_drawing_the_card_asks_no_server_and_no_keycloak(self, mcp_on):
        from app.services import mcp_downstream, mcp_gateway

        with patch.object(mcp_downstream, "_http", side_effect=AssertionError("a server was asked")), \
                patch.object(mcp_gateway, "_post_token", side_effect=AssertionError("Keycloak was asked")):
            assert len(self._rows()) == 3


# ---------------------------------------------------------------------------
# The tab as a whole
# ---------------------------------------------------------------------------

class TestBuild:
    def test_a_card_per_section_of_the_tab(self, db_session):
        from app.services import admin_nav

        view = system_status.build(db_session, {})
        ids = [card["id"] for card in view["cards"]]
        assert ids == ["status-servers", "status-cloud", "status-database", "status-jobs", "status-services", "keycloak-status"]
        assert [tile["id"] for tile in view["summary"]] == ids
        sections = [section.id for section in admin_nav.SECTIONS if section.tab == "status"]
        assert sections == ["status-summary"] + ids
        # The MCP gateway's panel (/admin/mcp) has its own, in the order of its page.
        mcp = system_status.build(db_session, {}, cards_of=system_status.MCP_CARDS)
        mcp_ids = [card["id"] for card in mcp["cards"]]
        assert mcp_ids == ["mcp-sign-in", "status-mcp"]
        assert [section.id for section in admin_nav.MCP_SECTIONS] == ["mcp-status", *mcp_ids, "mcp-servers"]

    def test_every_row_has_its_shape_and_a_known_state(self, db_session):
        view = system_status.build(db_session, {})
        rows = [row for card in view["cards"] for row in card["rows"]]
        assert len(rows) > 15
        for row in rows:
            assert set(row) == {"id", "name", "state", "label", "lines", "check", "problems", "tip"}
            # The light's tooltip: what it is, its state, then what is known.
            assert row["tip"].split("\n") == [f"{row['name']}: {row['label']}", *row["lines"]]
            assert row["state"] in {"ok", "attention", "idle", "off"} and row["label"] and row["name"]
        assert len({row["id"] for row in rows}) == len(rows)

    def test_what_is_counted_and_what_goes_to_needs_attention(self, db_session):
        now = _utcnow()
        db_session.add(ScheduledJob(name="anomaly_scan", last_started_at=now, last_finished_at=now,
                                    last_status="error", last_detail="boom"))
        db_session.commit()
        billing._note_failed("azure", 502, httpx.ConnectTimeout(""))
        with patch.object(system_status.config, "get_azure_models_snapshot", return_value={"gpt": {}}):
            view = system_status.build(db_session, {})
        assert _row(_card(view, "status-cloud"), "azure")["state"] == "attention"
        # The job's record is the same on every worker; the failed request is this worker's own.
        assert [problem["card"] for problem in view["problems"]] == ["status-jobs"]
        assert view["attention"] == sum(1 for card in view["cards"] for row in card["rows"] if row["state"] == "attention")
        assert view["attention"] >= 2
        tiles = {tile["id"]: tile for tile in view["summary"]}
        assert tiles["status-jobs"]["state"] == "attention" and tiles["status-jobs"]["label"] == "1 to look at"
        assert tiles["status-cloud"]["state"] == "attention"

    def test_the_status_checks_results_are_read_from_its_table(self, db_session, monkeypatch):
        for name, value in {"LANGFUSE_HOST": "https://langfuse.example.com", "LANGFUSE_PUBLIC_KEY": "pk",
                            "LANGFUSE_SECRET_KEY": "sk", "LANGFUSE_SAMPLE_RATE": "1"}.items():
            monkeypatch.setenv(name, value)
        now = _utcnow()
        db_session.add(StatusProbe(name="langfuse", ok=False, detail="HTTP 503", checked_at=now - timedelta(minutes=2),
                                   since=now - timedelta(minutes=40)))
        db_session.add(ScheduledJob(name="status_probe", last_started_at=now - timedelta(minutes=2),
                                    last_finished_at=now - timedelta(minutes=2), last_status="ok",
                                    last_detail="1 checked, 1 not answering: langfuse"))
        db_session.commit()
        view = system_status.build(db_session, {})
        assert _row(_card(view, "status-services"), "langfuse")["state"] == "attention"
        assert [problem["card"] for problem in view["problems"]] == ["status-services"]
        assert view["check"]["on"] is True and view["check"]["every"] == "5 min" and view["check"]["last"]
        assert _row(_card(view, "status-jobs"), "job-status_probe")["state"] == "ok"
        # A result too old to say anything about now is not shown: the row is what it was without the check.
        row = db_session.get(StatusProbe, "langfuse")
        row.checked_at = now - timedelta(hours=3)
        db_session.add(row)
        db_session.commit()
        assert _row(_card(system_status.build(db_session, {}), "status-services"), "langfuse")["state"] == "idle"

    def test_the_check_switched_off(self, db_session, monkeypatch):
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "0")
        db_session.add(StatusProbe(name="langfuse", ok=False, detail="HTTP 503"))
        db_session.commit()
        view = system_status.build(db_session, {})
        assert view["check"] == {"on": False, "every": "", "last": ""} and view["problems"] == []
        assert _row(_card(view, "status-jobs"), "job-status_probe")["state"] == "off"

    def test_results_that_cannot_be_read_leave_the_tab_standing(self, db_session):
        with patch.object(system_status.status_probe, "fresh_results", side_effect=RuntimeError("no such table")):
            view = system_status.build(db_session, {})
        assert len(view["cards"]) == len(system_status.CARDS) == 6 and view["check"]["on"] is False

    def test_a_card_says_its_state_for_its_group_of_lights(self, db_session):
        view = system_status.build(db_session, {})
        for card, tile in zip(view["cards"], view["summary"]):
            assert (card["state"], card["label"]) == (tile["state"], tile["label"])

    def test_a_tile_never_says_ok_of_what_nothing_has_used(self):
        def card(*states):
            return {"id": "c", "title": "C", "error": "", "rows": [{"state": state} for state in states]}

        assert system_status._summary(card("idle", "off"))["state"] == "idle"
        assert system_status._summary(card("off", "off"))["label"] == "Nothing on"
        assert system_status._summary(card())["label"] == "Nothing configured"
        assert system_status._summary(card("ok", "idle", "off"))["state"] == "ok"
        assert system_status._summary(card("ok", "attention", "attention"))["label"] == "2 to look at"
        assert system_status._summary({"id": "c", "title": "C", "error": "could not be read", "rows": []})["state"] == "attention"

    def test_a_row_that_cannot_be_put_together_spares_the_others(self, db_session):
        with patch.object(system_status.mailer, "status", side_effect=RuntimeError("smtp://user:pw@mail.internal")):
            card = system_status.services_card(db_session, {})
        assert len(card["rows"]) == 6
        mail = _row(card, "mail")
        assert mail["state"] == "attention" and mail["lines"] == ["This row could not be put together (RuntimeError)."]
        assert "mail.internal" not in json.dumps(card)
        assert _row(card, "client-settings")["state"] == "ok"

    def test_a_card_that_cannot_be_read_spares_the_others(self, db_session):
        def boom(session, leavers):
            raise RuntimeError("postgresql://gateway:pw@db.internal/gateway")

        cards = tuple((card_id, title, boom if card_id == "status-jobs" else build)
                      for card_id, title, build in system_status.CARDS)
        with patch.object(system_status, "CARDS", cards):
            view = system_status.build(db_session, {})
        assert len(view["cards"]) == len(system_status.CARDS) == 6
        assert _card(view, "status-jobs")["error"] == "This card could not be read (RuntimeError). The gateway's log says why."
        assert "db.internal" not in json.dumps(view)
        assert _card(view, "status-database")["rows"] and view["attention"] >= 1

    def test_no_secret_is_in_it(self, db_session, monkeypatch):
        secrets = {
            "EXCHANGE_PASSWORD": "mail-password-1", "LANGFUSE_SECRET_KEY": "sk-lf-secret-2",
            "KEYCLOAK_CLIENT_SECRET": "gateway-secret-3", "OFFBOARDING_KEYCLOAK_CLIENT_SECRET": "directory-secret-4",
        }
        for name, value in secrets.items():
            monkeypatch.setenv(name, value)
        for name, value in {
            "EXCHANGE_SERVER": "mail.example.com", "EXCHANGE_USER": "gateway", "EXCHANGE_EMAIL": "gateway@example.com",
            "COMPANY_EMAIL_DOMAIN": "example.com", "LANGFUSE_HOST": "https://langfuse.example.com",
            "LANGFUSE_PUBLIC_KEY": "pk-lf-1",
        }.items():
            monkeypatch.setenv(name, value)
        routes = {"llm-a": {"base_url": "http://gpu-1:8000/v1", "type": "llm", "api_key": "vllm-key-5"}}
        azure = {"gpt": {"api_key": "azure-key-6", "endpoint": "https://x.openai.azure.com"}}
        with (
            patch.object(system_status.config, "get_model_routing_snapshot", return_value=routes),
            patch.object(system_status.config, "get_azure_models_snapshot", return_value=azure),
        ):
            said = json.dumps(system_status.build(db_session, {}))
        for value in (*secrets.values(), "vllm-key-5", "azure-key-6"):
            assert value not in said

    def test_the_module_knows_no_request_and_no_router(self):
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(system_status))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        assert not any(name.startswith(("fastapi", "starlette", "app.routers", "httpx")) for name in imported)
        # No engine of its own: it reads with the page's session.
        assert not hasattr(system_status, "engine")


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

class TestPage:
    def test_the_tab_a_light_per_row_and_a_card_each(self, client, admin_user):
        body = client.get("/admin", headers=_admin()).text
        assert 'data-tab="status"' in body
        assert body.index('data-panel="overview"') < body.index('data-panel="status"') < body.index('data-panel="users"')
        panel = _panel(body)
        for card_id in ("status-servers", "status-cloud", "status-database", "status-jobs", "status-services", "keycloak-status"):
            assert f'id="{card_id}" data-section' in panel and f'data-status-group="{card_id}"' in panel
        # A light per row, with the row's state, and what it is when pointed at.
        assert panel.count("data-light=") == panel.count("data-status-row=") > 15
        assert 'data-light="db-connection" data-state="ok"' in panel and 'data-light="mail" data-state="off"' in panel
        light = panel[panel.index('data-light="db-connection"'):]
        light = light[:light.index("</button>")]
        assert 'data-tip="Connection: Reachable' in light and 'aria-label="Connection: Reachable"' in light
        assert "gwAdminReveal(&#39;status-database&#39;)" in light or "gwAdminReveal('status-database')" in light
        assert 'data-status-row="db-connection" data-state="ok"' in panel
        assert 'data-status-row="job-anomaly_scan"' in panel and 'data-status-row="mail" data-state="off"' in panel
        assert "/admin/guide#status-tab" in panel

    def test_it_shows_and_changes_nothing(self, client, admin_user):
        panel = _panel(client.get("/admin", headers=_admin()).text)
        assert "<form" not in panel and "<input" not in panel and "<select" not in panel
        # Its only buttons are the lights, which jump to a card of this tab.
        assert panel.count("<button") == panel.count("data-light=")
        assert panel.count("onclick=") == panel.count("onclick=\"gwAdminReveal(")

    def test_opening_the_page_asks_no_downstream_anything(self, client, admin_user):
        from app.core import server_state
        from app.services import mailer

        mock = client.__httpx_mock__
        mock.reset_mock()
        with (
            patch.object(httpx, "get", side_effect=AssertionError("the page probed")),
            patch.object(httpx, "post", side_effect=AssertionError("the page probed")),
            patch.object(httpx, "request", side_effect=AssertionError("the page probed")),
            patch.object(mailer, "send", side_effect=AssertionError("the page mailed")),
            patch.object(server_state, "get_health_client", side_effect=AssertionError("the page probed")),
        ):
            resp = client.get("/admin", headers=_admin())
        assert resp.status_code == 200 and 'data-status-row="db-connection"' in resp.text
        assert not mock.post.called and not mock.get.called and not mock.send.called

    def test_nothing_wrong_adds_nothing_to_needs_attention(self, client, admin_user):
        body = client.get("/admin", headers=_admin()).text
        assert 'id="statusAttention"' not in body and "system status item" not in body

    def test_a_failed_job_is_under_needs_attention_and_jumps_to_its_card(self, client, admin_user, db_session):
        now = _utcnow()
        db_session.add(ScheduledJob(name="weekly_reports", last_started_at=now, last_finished_at=now,
                                    last_status="error", last_detail="<b>boom</b>"))
        db_session.commit()
        body = client.get("/admin", headers=_admin()).text
        strip = body[body.index('id="adminAttention"'):body.index('data-panel="overview"')]
        assert "1 system status item" in strip and 'id="statusAttention"' in strip
        assert "Background job &#39;Weekly reports&#39; failed at " in strip
        assert "gwAdminReveal(&#39;status-jobs&#39;)" in strip or "gwAdminReveal('status-jobs')" in strip
        panel = _panel(body)
        assert 'data-status-row="job-weekly_reports" data-state="attention"' in panel
        # What a job wrote is shown escaped.
        assert "<b>boom</b>" not in body and "&lt;b&gt;boom&lt;/b&gt;" in panel

    def test_a_card_with_nothing_to_look_at_starts_folded(self, client, admin_user, db_session):
        now = _utcnow()
        db_session.add(ScheduledJob(name="anomaly_scan", last_started_at=now, last_finished_at=now, last_status="error"))
        db_session.commit()
        panel = _panel(client.get("/admin", headers=_admin()).text)
        # The lights are the first look; the details of what is fine are one line each.
        assert 'id="status-database" data-section data-fold-default' in panel
        assert 'id="status-jobs" data-section  class=' in panel and 'id="status-summary" data-section class=' in panel

    def test_what_a_light_says_is_escaped(self, client, admin_user, db_session):
        now = _utcnow()
        db_session.add(ScheduledJob(name="anomaly_scan", last_started_at=now, last_finished_at=now, last_status="error",
                                    last_detail='"><script>alert(1)</script>'))
        db_session.commit()
        body = client.get("/admin", headers=_admin()).text
        assert "<script>alert(1)</script>" not in body and "&lt;script&gt;alert(1)&lt;/script&gt;" in _panel(body)

    def test_the_page_says_how_fresh_the_lights_are(self, client, admin_user, db_session, monkeypatch):
        panel = _panel(client.get("/admin", headers=_admin()).text)
        assert "Outside services are checked every 5 min; not yet since the start." in panel
        now = _utcnow()
        db_session.add(ScheduledJob(name="status_probe", last_started_at=now, last_finished_at=now, last_status="ok"))
        db_session.commit()
        assert "checked every 5 min; last at 20" in _panel(client.get("/admin", headers=_admin()).text)
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "0")
        assert "The background check of outside services is off" in _panel(client.get("/admin", headers=_admin()).text)

    def test_the_tab_counts_what_is_to_look_at(self, client, admin_user, db_session):
        with patch("app.routers.admin.page.status_view.build", return_value={**system_status.empty(), "attention": 0}):
            assert "to look at</span>" not in client.get("/admin", headers=_admin()).text.split('data-panel="overview"')[0]
        with patch("app.routers.admin.page.status_view.build", return_value={**system_status.empty(), "attention": 3}):
            assert "3 to look at" in client.get("/admin", headers=_admin()).text.split('data-panel="overview"')[0]

    def test_a_status_that_cannot_be_read_does_not_take_the_page_down(self, client, admin_user):
        with patch("app.routers.admin.page.status_view.build", side_effect=RuntimeError("boom")):
            resp = client.get("/admin", headers=_admin())
        assert resp.status_code == 200 and "The status could not be read" in _panel(resp.text)
