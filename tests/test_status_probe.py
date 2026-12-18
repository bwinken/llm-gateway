"""The background status check (``app/services/status_probe.py``): one worker
asks, every few minutes, whether the outside services the gateway is set up
to use are there, and keeps the answer in ``status_probes`` for the admin's
*Status* tab.

It reads and nothing else: no inference, no mail, no sign-in, no Admin API."""

from __future__ import annotations

import ast
import inspect
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest

from app.core import keycloak
from app.models.schema import ScheduledJob, StatusProbe
from app.services import langfuse_reader, scheduler, status_probe
from tests.conftest import guardrails_settings

_JUDGE = guardrails_settings(enabled=True, base_url="http://judge:8000/v1", model="judge-4b", api_key="jk-secret",
                      input_cloud={"mode": "monitor", "policy": "No customer data."})
_AZURE = {
    "gpt": {"type": "llm", "endpoint": "https://a.openai.azure.com", "api_key": "azure-key-1"},
    "gpt-mini": {"type": "llm", "endpoint": "https://a.openai.azure.com/openai", "api_key": "azure-key-1"},
    "embed": {"type": "embedding", "endpoint": "https://b.openai.azure.com", "api_key": "azure-key-2"},
}


@pytest.fixture(autouse=True)
def _nothing_configured(monkeypatch):
    """Each test says what is set up: none of the developer's own settings,
    and none of the conftest's Azure models."""
    for name in ("SSO_PROVIDER", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_JWKS_URL", "KEYCLOAK_CA_FILE", "LANGFUSE_HOST",
                 "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "AZURE_HTTP_PROXY", "AZURE_INSECURE",
                 "STATUS_PROBE_INTERVAL_S", "AD_DETECTOR_WEBHOOK_SECRET", "AD_DETECTOR_API_URL", "AD_DETECTOR_CA_FILE",
                 "AD_DETECTOR_KEYCLOAK_URL", "AD_DETECTOR_KEYCLOAK_CLIENT_ID", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(status_probe, "RETRY_AFTER_S", 0.0)
    with (
        patch.object(status_probe.config, "get_azure_models_snapshot", return_value={}),
        patch.object(status_probe.config, "get_guardrails_settings", return_value=guardrails_settings()),
    ):
        yield


def _keycloak_sign_in(monkeypatch) -> None:
    monkeypatch.setenv("SSO_PROVIDER", "keycloak")
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://sso.example.com/realms/company")


def _langfuse(monkeypatch) -> None:
    monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example.com")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-1")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-very-secret")


def _answers(handler, seen: list | None = None):
    """Stands in for ``status_probe._http``: a client whose requests go to ``handler``."""
    def make(**kwargs):
        if seen is not None:
            seen.append(kwargs)
        return httpx.Client(transport=httpx.MockTransport(handler))
    return make


# ---------------------------------------------------------------------------
# What is checked
# ---------------------------------------------------------------------------

class TestTargets:
    def test_nothing_set_up_is_nothing_to_check(self):
        assert status_probe.targets() == {}

    def test_keycloak_only_while_sign_in_is_keycloak(self, monkeypatch):
        monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://sso.example.com/realms/company")
        assert status_probe.targets() == {}    # sign-in is AuthCenter's: the gateway checks no Keycloak token
        monkeypatch.setenv("SSO_PROVIDER", "keycloak")
        assert list(status_probe.targets()) == ["keycloak"]

    def test_langfuse_when_configured(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.example.com")
        assert status_probe.targets() == {}
        _langfuse(monkeypatch)
        assert list(status_probe.targets()) == ["langfuse"]

    def test_the_judge_model_while_guardrails_judges_something(self):
        with patch.object(status_probe.config, "get_guardrails_settings", return_value=_JUDGE):
            assert list(status_probe.targets()) == ["guardrails"]
        # Switched on with every scope Off, it judges nothing: its server is not asked.
        idle = guardrails_settings(enabled=True, base_url="http://judge:8000/v1", model="judge-4b")
        with patch.object(status_probe.config, "get_guardrails_settings", return_value=idle):
            assert status_probe.targets() == {}

    def test_an_azure_endpoint_once_however_many_models_share_it(self):
        with patch.object(status_probe.config, "get_azure_models_snapshot", return_value=_AZURE):
            assert sorted(status_probe.targets()) == ["azure:a.openai.azure.com", "azure:b.openai.azure.com"]

    def test_one_host_with_two_keys_is_two_checks(self):
        models = {**_AZURE, "other": {"endpoint": "https://a.openai.azure.com", "api_key": "azure-key-9"}}
        with patch.object(status_probe.config, "get_azure_models_snapshot", return_value=models):
            names = sorted(status_probe.targets())
        assert names == ["azure:a.openai.azure.com", "azure:a.openai.azure.com (2)", "azure:b.openai.azure.com"]
        # A name never holds a key.
        assert "azure-key" not in " ".join(names)

    def test_bedrock_and_mail_are_not_asked(self, monkeypatch):
        monkeypatch.setenv("EXCHANGE_SERVER", "mail.example.com")
        with patch.object(status_probe.config, "get_bedrock_models_snapshot", return_value={"claude": {"region": "us-east-1"}}):
            assert status_probe.targets() == {}

    def test_a_setting_that_cannot_be_read_costs_its_check_only(self, monkeypatch):
        _langfuse(monkeypatch)
        with patch.object(status_probe.config, "get_guardrails_settings", side_effect=RuntimeError("boom")):
            assert list(status_probe.targets()) == ["langfuse"]


_MCP_REGISTRY = '''
[servers.app-a]
url = "https://app-a.internal.test/mcp"
audience = "app-a"

[servers.app-off]
url = "https://app-off.internal.test/mcp"
audience = "app-off"
enabled = false
'''


@pytest.fixture
def mcp_registered(monkeypatch, tmp_path):
    """The MCP gateway on, with one server in use and one switched off."""
    from app.services import mcp_servers

    _keycloak_sign_in(monkeypatch)
    monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
    path = tmp_path / "mcp_servers.toml"
    path.write_text(_MCP_REGISTRY, encoding="utf-8")
    with patch.object(mcp_servers, "SERVERS_PATH", path):
        mcp_servers.reset_cache()
        yield monkeypatch
    mcp_servers.reset_cache()


class TestTheAdDetectorsApi:
    """The other direction of the AD detector: the API the gateway asks.
    Whether it is there, and never as the module's client."""

    @pytest.fixture()
    def served(self, monkeypatch):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        monkeypatch.setenv("AD_DETECTOR_WEBHOOK_SECRET", "test-webhook-secret-0123456789")
        monkeypatch.setenv("AD_DETECTOR_API_URL", "https://directory.test/directory/v1/")
        monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_URL", "https://keycloak.test/realms/company")
        monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
        monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "s3cret-value")
        return monkeypatch

    def test_only_while_the_webhook_is_served_and_the_address_is_set(self, served):
        assert list(status_probe.targets()) == ["ad-detector-api"]
        served.delenv("AD_DETECTOR_API_URL")
        assert status_probe.targets() == {}             # events need no API: nothing to ask
        served.setenv("AD_DETECTOR_API_URL", "https://directory.test/directory/v1")
        served.setenv("AD_DETECTOR_ENABLED", "")
        assert status_probe.targets() == {}             # with the module off nothing of the gateway asks it

    def test_it_is_asked_without_a_token_and_nobody_is_signed_in(self, served):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(401, json={"detail": "who are you"})

        with patch.object(status_probe, "_http", _answers(handler)):
            ok, line = status_probe.targets()["ad-detector-api"]()
        assert ok is True and "asks for a token" in line
        (call,) = calls     # one request, to the API: none to Keycloak
        assert call.method == "GET" and str(call.url) == "https://directory.test/directory/v1/users?limit=1"
        assert "authorization" not in call.headers and call.content == b""

    @pytest.mark.parametrize("status, ok, said", [
        (403, True, "asks for a token"), (404, True, "AD_DETECTOR_API_URL"), (429, True, "answered (HTTP 429)"),
        (200, True, "carried no token"), (502, False, "HTTP 502"), (503, False, "HTTP 503"),
    ])
    def test_what_an_answer_says_of_it(self, served, status, ok, said):
        with patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(status, text="the body"))):
            outcome = status_probe._try(status_probe.targets()["ad-detector-api"])
        assert outcome[0] is ok and said in outcome[1] and "the body" not in outcome[1]

    def test_not_reached_is_a_type_and_never_the_address(self, served):
        def handler(request):
            raise httpx.ConnectError("directory.test refused")

        with patch.object(status_probe, "_http", _answers(handler)):
            results = status_probe.check_all()
        assert results == {"ad-detector-api": (False, "not reached (ConnectError)")}

    def test_its_own_ca_file_is_what_the_request_trusts(self, served):
        seen: list = []
        with patch.object(status_probe.ad_detector, "api_verify", return_value="the-ca") as verify, \
                patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(401), seen)):
            status_probe.targets()["ad-detector-api"]()
        assert seen == [{"verify": "the-ca"}] and verify.call_count == 1


class TestMcpServers:
    def _mcp(self) -> dict:
        return {name: check for name, check in status_probe.targets().items() if name.startswith("mcp:")}

    def test_a_registered_server_in_use_is_checked_while_the_mcp_gateway_is_on(self, mcp_registered):
        assert list(self._mcp()) == ["mcp:app-a"]      # not the one switched off
        mcp_registered.setenv("MCP_GATEWAY_ENABLED", "")
        assert self._mcp() == {}                        # nothing would be forwarded to it either

    def test_it_is_asked_without_a_token_and_asking_for_one_is_a_server_that_works(self, mcp_registered):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(401, headers={"WWW-Authenticate": "Bearer"})

        with patch.object(status_probe, "_http", _answers(handler)):
            ok, line = self._mcp()["mcp:app-a"]()
        assert ok is True and "asks for a token" in line
        (call,) = calls
        assert call.method == "GET" and str(call.url) == "https://app-a.internal.test/mcp"
        # Nothing is presented: no token is exchanged for a health check.
        assert "authorization" not in call.headers and call.content == b""

    @pytest.mark.parametrize("status, ok, said", [
        (403, True, "asks for a token"), (405, True, "answered (HTTP 405)"), (404, True, "answered (HTTP 404)"),
        (200, True, "carried no token"), (502, False, "HTTP 502"), (503, False, "HTTP 503"),
    ])
    def test_what_an_answer_says_of_it(self, mcp_registered, status, ok, said):
        with patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(status, text="body"))):
            outcome = status_probe._try(self._mcp()["mcp:app-a"])
        assert outcome[0] is ok and said in outcome[1]

    def test_one_that_is_not_reached_is_a_kind_and_no_address(self, mcp_registered):
        def down(request):
            raise httpx.ConnectError("no route to app-a.internal.test")

        with patch.object(status_probe, "_http", _answers(down)):
            assert status_probe._try(self._mcp()["mcp:app-a"]) == (False, "not reached (ConnectError)")

    def test_its_answer_is_not_read(self, mcp_registered):
        # A server that answers a request without a token may answer with a
        # stream that never ends: the status line is all that is read.
        class Endless(httpx.SyncByteStream):
            def __iter__(self):
                raise AssertionError("the body was read")

        with patch.object(status_probe, "_http", _answers(
            lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Endless())
        )):
            ok, line = self._mcp()["mcp:app-a"]()
        assert ok is True and "carried no token" in line


# ---------------------------------------------------------------------------
# What an answer says
# ---------------------------------------------------------------------------

class TestAnswer:
    def test_only_a_refused_key_and_a_5xx_prove_a_fault(self):
        assert status_probe._answer(200, "answered, key accepted") == (True, "answered, key accepted")
        assert status_probe._answer(401, "x") == (False, "the key was refused (HTTP 401)")
        assert status_probe._answer(403, "x")[0] is False
        assert status_probe._answer(503, "x") == (False, "HTTP 503")
        # A server without the path asked for is a server that is there.
        ok, line = status_probe._answer(404, "x")
        assert ok is True and "HTTP 404" in line and "not verified" in line

    def test_keycloak_is_asked_as_the_token_check_asks(self, monkeypatch):
        _keycloak_sign_in(monkeypatch)
        monkeypatch.setenv("KEYCLOAK_CA_FILE", "/etc/ssl/company-ca.pem")
        asked = []

        def keys(url, ca_file):
            asked.append((url, ca_file))
            return {"keys": []}

        with patch.object(keycloak, "_fetch_jwks", side_effect=keys), \
             patch.object(keycloak, "_parse_jwks", return_value={"a": object(), "b": object()}):
            assert status_probe._keycloak() == (True, "2 signing keys read from the realm")
        # The realm's public key set, with the CA file the gateway trusts it by: no credential is sent.
        assert asked == [("https://sso.example.com/realms/company/protocol/openid-connect/certs", "/etc/ssl/company-ca.pem")]

    def test_keycloak_not_reached_is_a_kind_never_a_text(self, monkeypatch):
        _keycloak_sign_in(monkeypatch)
        with patch.object(keycloak, "_fetch_jwks", side_effect=httpx.ConnectError("no route to sso.internal.example")):
            ok, line = status_probe._keycloak()
        assert ok is False and "ConnectError" in line and "internal.example" not in line
        resp = httpx.Response(503, request=httpx.Request("GET", "https://sso.internal.example/certs"))
        with patch.object(keycloak, "_fetch_jwks", side_effect=httpx.HTTPStatusError("x", request=resp.request, response=resp)):
            ok, line = status_probe._keycloak()
        assert ok is False and "HTTP 503" in line and "internal.example" not in line

    def test_the_judge_server_is_asked_for_its_models(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"data": [{"id": "judge-4b"}, {"id": "other"}]})

        with patch.object(status_probe, "_http", _answers(handler)):
            assert status_probe._guardrails_judge(_JUDGE) == (True, "answered, and serves the judge model")
        assert len(calls) == 1 and calls[0].method == "GET" and str(calls[0].url) == "http://judge:8000/v1/models"
        assert calls[0].headers["authorization"] == "Bearer jk-secret"

    def test_a_judge_server_without_the_model_is_not_working(self):
        with patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(200, json={"data": [{"id": "something-else"}]}))):
            ok, line = status_probe._guardrails_judge(_JUDGE)
        assert ok is False and "not among the models it serves" in line

    def test_a_judge_answer_that_lists_nothing_is_still_an_answer(self):
        with patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(200, text="ok"))):
            assert status_probe._guardrails_judge(_JUDGE) == (True, "answered")
        with patch.object(status_probe, "_http", _answers(lambda r: httpx.Response(401, json={}))):
            assert status_probe._guardrails_judge(_JUDGE)[0] is False

    def test_azure_is_asked_for_its_model_list_through_azures_own_proxy(self, monkeypatch):
        monkeypatch.setenv("AZURE_HTTP_PROXY", "http://proxy.example.com:3128")
        monkeypatch.setenv("AZURE_INSECURE", "true")
        calls, made = [], []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"data": []})

        with patch.object(status_probe.config, "get_azure_models_snapshot", return_value=_AZURE), \
             patch.object(status_probe, "_http", _answers(handler, made)):
            results = status_probe.check_all()
        assert results == {
            "azure:a.openai.azure.com": (True, "answered, key accepted"),
            "azure:b.openai.azure.com": (True, "answered, key accepted"),
        }
        # A read beside the URL requests go to; nothing is posted, so nothing is billed.
        assert sorted(str(call.url) for call in calls) == [
            "https://a.openai.azure.com/openai/v1/models", "https://b.openai.azure.com/openai/v1/models",
        ]
        assert {call.method for call in calls} == {"GET"}
        assert {call.headers["api-key"] for call in calls} == {"azure-key-1", "azure-key-2"}
        assert made == [{"verify": False, "proxy": "http://proxy.example.com:3128"}] * 2

    def test_langfuse_is_asked_for_the_keys_project(self, monkeypatch):
        _langfuse(monkeypatch)
        real, calls = httpx.Client, []

        def answering(status):
            def handler(request):
                calls.append(request)
                return httpx.Response(status, json={})
            return lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs)

        with patch.object(langfuse_reader.httpx, "Client", answering(200)):
            assert langfuse_reader.reachable() == (True, "answered, key pair accepted")
        assert str(calls[0].url) == "https://langfuse.example.com/api/public/projects" and calls[0].method == "GET"
        assert calls[0].headers["authorization"].startswith("Basic ")
        with patch.object(langfuse_reader.httpx, "Client", answering(401)):
            assert langfuse_reader.reachable() == (False, "the key pair was refused (HTTP 401)")
        with patch.object(langfuse_reader.httpx, "Client", answering(502)):
            assert langfuse_reader.reachable() == (False, "HTTP 502")
        with patch.object(langfuse_reader.httpx, "Client", answering(404)):
            ok, line = langfuse_reader.reachable()
        assert ok is True and "not verified" in line

    def test_langfuse_not_reached_never_raises(self, monkeypatch):
        _langfuse(monkeypatch)
        real = httpx.Client

        def refuse(request):
            raise httpx.ConnectTimeout("langfuse.internal.example")

        with patch.object(langfuse_reader.httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(refuse), **kwargs)):
            assert langfuse_reader.reachable() == (False, "not reached (ConnectTimeout)")
        monkeypatch.delenv("LANGFUSE_HOST")
        assert langfuse_reader.reachable() == (False, "not configured")


# ---------------------------------------------------------------------------
# A round
# ---------------------------------------------------------------------------

def _targets(**checks):
    return patch.object(status_probe, "targets", return_value=dict(checks))


class TestRun:
    def test_a_row_per_thing_checked_updated_in_place(self, db_session):
        with _targets(keycloak=lambda: (True, "2 signing keys read from the realm"), langfuse=lambda: (False, "HTTP 503")):
            assert status_probe.run(db_session) == "2 checked, 1 not answering: langfuse"
        first = {row.name: (row.ok, row.detail, row.since) for row in db_session.exec(_all()).all()}
        assert first["keycloak"][:2] == (True, "2 signing keys read from the realm") and first["langfuse"][:2] == (False, "HTTP 503")
        with _targets(keycloak=lambda: (True, "2 signing keys read from the realm"), langfuse=lambda: (True, "answered")):
            assert status_probe.run(db_session) == "2 checked, all answering"
        rows = {row.name: row for row in db_session.exec(_all()).all()}
        assert len(rows) == 2 and rows["langfuse"].ok is True
        # ``since`` moves only when the state does.
        assert rows["keycloak"].since == first["keycloak"][2] and rows["langfuse"].since > first["langfuse"][2]

    def test_a_service_no_longer_configured_has_no_row(self, db_session):
        with _targets(keycloak=lambda: (True, "ok"), guardrails=lambda: (False, "HTTP 500")):
            status_probe.run(db_session)
        with _targets(keycloak=lambda: (True, "ok")):
            status_probe.run(db_session)
        assert [row.name for row in db_session.exec(_all()).all()] == ["keycloak"]
        with _targets():
            assert status_probe.run(db_session) == "nothing to check"
        assert db_session.exec(_all()).all() == []

    def test_one_failure_is_tried_again_before_it_is_believed(self, db_session):
        answers = iter([(False, "not reached (ConnectError)"), (True, "answered")])
        with _targets(langfuse=lambda: next(answers)):
            status_probe.run(db_session)
        assert db_session.get(StatusProbe, "langfuse").ok is True
        calls = []

        def down():
            calls.append(1)
            return False, "HTTP 503"

        with _targets(langfuse=down):
            status_probe.run(db_session)
        assert len(calls) == 2 and db_session.get(StatusProbe, "langfuse").ok is False

    def test_a_check_that_raises_is_a_kind_and_spares_the_others(self, db_session):
        def boom():
            raise httpx.ConnectError("https://user:pw@azure.internal.example/openai/v1/models")

        with _targets(**{"azure:a": boom, "langfuse": lambda: (True, "answered")}):
            assert status_probe.run(db_session) == "2 checked, 1 not answering: azure:a"
        row = db_session.get(StatusProbe, "azure:a")
        assert row.ok is False and row.detail == "not reached (ConnectError)"
        assert db_session.get(StatusProbe, "langfuse").ok is True

    def test_the_line_kept_is_short(self, db_session):
        with _targets(langfuse=lambda: (False, "x" * 900 + "\nsecond line")):
            status_probe.run(db_session)
        assert len(db_session.get(StatusProbe, "langfuse").detail) <= 160

    def test_no_key_is_in_what_is_kept(self, db_session, monkeypatch):
        _langfuse(monkeypatch)

        def refuse(request):
            return httpx.Response(401, json={"error": "invalid key azure-key-1"})

        with (
            patch.object(status_probe.config, "get_azure_models_snapshot", return_value=_AZURE),
            patch.object(status_probe.config, "get_guardrails_settings", return_value=_JUDGE),
            patch.object(status_probe, "_http", _answers(refuse)),
            patch.object(langfuse_reader, "reachable", return_value=(False, "the key pair was refused (HTTP 401)")),
        ):
            summary = status_probe.run(db_session)
        kept = json.dumps([[row.name, row.detail] for row in db_session.exec(_all()).all()]) + summary
        for secret in ("azure-key-1", "azure-key-2", "jk-secret", "sk-lf-very-secret", "invalid key"):
            assert secret not in kept
        assert all(not row.ok for row in db_session.exec(_all()).all())

    def test_everything_is_asked_before_the_database_is_used(self, db_session):
        class Watched:
            """The job's session: says whether it was used yet."""
            used = False

            def __getattr__(self, name):
                Watched.used = True
                return getattr(db_session, name)

        def check():
            assert Watched.used is False, "a connection would be held while the service answers"
            return True, "answered"

        with _targets(keycloak=check, langfuse=check):
            status_probe.run(Watched())
        assert Watched.used is True

    def test_a_change_of_state_is_a_log_line(self, db_session):
        from app.core.logger import logger

        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
        try:
            with _targets(langfuse=lambda: (False, "HTTP 503")):
                status_probe.run(db_session)
                status_probe.run(db_session)   # still down: said once
            with _targets(langfuse=lambda: (True, "answered")):
                status_probe.run(db_session)
        finally:
            logger.remove(sink)
        assert [line for line in lines if line.startswith("Status check:")] == [
            "Status check: langfuse is not answering | HTTP 503", "Status check: langfuse is answering again",
        ]


def _all():
    from sqlmodel import select

    return select(StatusProbe).order_by(StatusProbe.name)


class TestWhatThePageReads:
    def test_fresh_results(self, db_session):
        with _targets(keycloak=lambda: (True, "2 signing keys read from the realm")):
            status_probe.run(db_session)
        found = status_probe.fresh_results(db_session)
        assert set(found) == {"keycloak"}
        assert set(found["keycloak"]) == {"ok", "detail", "checked", "since", "s_ago"}
        assert found["keycloak"]["ok"] is True and found["keycloak"]["s_ago"] < 60

    def test_a_result_too_old_says_nothing_about_now(self, db_session):
        with _targets(keycloak=lambda: (False, "HTTP 503")):
            status_probe.run(db_session)
        later = status_probe._utcnow()
        assert "keycloak" in status_probe.fresh_results(db_session, now=later + timedelta(minutes=19))
        assert status_probe.fresh_results(db_session, now=later + timedelta(minutes=21)) == {}

    def test_switched_off_shows_nothing(self, db_session, monkeypatch):
        with _targets(keycloak=lambda: (False, "HTTP 503")):
            status_probe.run(db_session)
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "0")
        assert status_probe.fresh_results(db_session) == {}


class TestTheJob:
    def test_every_five_minutes_unless_set(self, monkeypatch):
        assert status_probe.JOB.name == "status_probe" and status_probe.JOB.interval() == 300.0
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "60")
        assert status_probe.JOB.interval() == 60.0
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "0")
        assert status_probe.JOB.interval() == 0.0
        monkeypatch.setenv("STATUS_PROBE_INTERVAL_S", "soon")
        assert status_probe.JOB.interval() == 300.0

    def test_one_worker_runs_a_round(self, db_session):
        with _targets(keycloak=lambda: (True, "ok")):
            assert scheduler.run_if_due(status_probe.JOB) == "ok"
            assert scheduler.run_if_due(status_probe.JOB) is None   # claimed for this interval
        record = db_session.get(ScheduledJob, "status_probe")
        assert record.last_status == "ok" and record.last_detail == "1 checked, all answering"

    def test_the_gateway_starts_it(self):
        import app.main as main

        assert "status_probe.JOB" in inspect.getsource(main)

    def test_it_only_reads(self):
        """No write to any service: every request it makes is a GET, and it
        calls neither the mailer, a proxy's forwarder nor Keycloak's Admin API."""
        source = inspect.getsource(status_probe)
        tree = ast.parse(source)
        called = {
            (ast.unparse(node.func.value), node.func.attr)
            for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        writes = {(on, name) for on, name in called if name in {"post", "put", "patch", "delete", "send", "request"}}
        assert writes == {("session", "delete")}    # its own table's row of a service no longer configured
        assert ("client", "get") in called
        # The requests whose body is not read (an MCP server, the AD detector's API) are GETs too.
        streams = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "stream"
        ]
        assert [ast.unparse(node.args[0]) for node in streams] == ["'GET'", "'GET'"]
        # And nobody is signed in for a check: not the AD detector's client either.
        assert not any(name in {"api_sign_in", "api_call", "resync"} for _on, name in called)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
        assert not any(name.startswith(("fastapi", "starlette", "app.routers")) for name in imported)
        assert not imported & {"app.services.mailer", "app.services.offboarding", "app.services.on_behalf_lookup",
                               "app.services.billing"}
