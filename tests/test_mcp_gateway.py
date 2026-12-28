"""The MCP gateway (beta): ``POST /mcp`` (app/routers/mcp_api.py), what it
answers (app/services/mcp_gateway.py), the sign-in metadata, and the token
check (``keycloak.decode_for``, for the gateway's own client: MCP has none
of its own).

Tokens here are really signed (RS256) and really verified; only the HTTP
read of the realm's key set, and the call to Keycloak's token endpoint, are
replaced."""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlmodel import select

from app.core import auth as _auth
from app.core import keycloak
from app.models.schema import User
from app.services import mcp_gateway

from .conftest import auth_header

# The suite replaces ``auth._decode_jwt`` with a stand-in; a test that
# compares MCP's check with the sign-in's puts the real one back.
_REAL_DECODE = _auth._decode_jwt

ISSUER = "https://sso.example.test/realms/company"
SIGN_IN_CLIENT = "llm_gateway"   # the gateway's own client: people sign in with it
AUDIENCE = SIGN_IN_CLIENT        # ... and a caller's token is issued for it (no client of its own)
TOOLS = "llm_gateway_tools"                  # the program that signs a person in

_REALM_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

_JWK = {
    **pyjwt.algorithms.RSAAlgorithm.to_jwk(_REALM_KEY.public_key(), as_dict=True),
    "kid": "realm-1", "alg": "RS256", "use": "sig",
}


def _claims(**over) -> dict:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "exp": now + 300,
        "iat": now,
        "typ": "Bearer",
        "azp": TOOLS,
        "aud": AUDIENCE,
        "sub": "f3b0c1de-0000-4000-8000-000000000001",
        "preferred_username": "alice",
        "name": "Alice Chen",
        "org_code": "RD-7",
        "resource_access": {
            # May use the gateway at all, as on the web UI. What the person holds in
            # the applications is not in it: the gateway asks Keycloak.
            SIGN_IN_CLIENT: {"roles": ["read"]},
        },
    }
    claims.update(over)
    return {k: v for k, v in claims.items() if v is not None}


def _token(key=_REALM_KEY, **over) -> str:
    return pyjwt.encode(_claims(**over), key, algorithm="RS256", headers={"kid": "realm-1"})


def _bearer(token: str | None = None) -> dict:
    return {"Authorization": f"Bearer {token or _token()}"}


def _rpc(method: str, params: dict | None = None, message_id: int | str = 1) -> dict:
    message = {"jsonrpc": "2.0", "id": message_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _call(client, method: str, params: dict | None = None, **kwargs):
    return client.post("/mcp", json=_rpc(method, params), headers=_bearer(), **kwargs)


META = ("gateway__search_tools", "gateway__list_sources", "gateway__call_tool")


def _through(name: str, arguments: dict | None = None) -> dict:
    """The ``tools/call`` params for a tool: one a client is listed is called
    as it is, any other through ``gateway__call_tool``, as a client must."""
    if name in META:
        return {"name": name, "arguments": arguments or {}}
    return {"name": "gateway__call_tool", "arguments": {"name": name, "arguments": arguments or {}}}


def _tool(client, name: str, arguments: dict | None = None) -> dict:
    r = _call(client, "tools/call", _through(name, arguments))
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture
def mcp_env(monkeypatch):
    """Keycloak as the sign-in, the MCP gateway switched on, the realm's keys served."""
    for name in (
        "KEYCLOAK_JWKS_URL", "KEYCLOAK_USERNAME_CLAIM", "KEYCLOAK_ORG_CLAIM", "KEYCLOAK_CA_FILE",
        "MCP_KEYCLOAK_CLIENT_ID", "MCP_KEYCLOAK_CLIENT_SECRET", "MCP_KEYCLOAK_TOKEN_URL", "MCP_ALLOWED_CLIENTS",
        "MCP_PUBLIC_URL", "MCP_SCOPES", "MCP_DIAGNOSTIC_TOOLS", "MCP_CLIENT_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_CLIENT_ID", SIGN_IN_CLIENT)
    monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("KEYCLOAK_CLIENT_SECRET", "s3cret-of-the-gateway")
    keycloak.reset_keys()
    with (
        patch.object(keycloak, "_fetch_jwks", return_value={"keys": [_JWK]}),
        # No test reaches for a real token endpoint: one that needs an answer patches it.
        patch.object(mcp_gateway, "_post_token", side_effect=httpx.ConnectError("no Keycloak in this test")),
    ):
        yield monkeypatch
    keycloak.reset_keys()


class TestOffUnlessSwitchedOn:
    PATHS = ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"]

    def test_off_by_default(self, client, test_user):
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer()).status_code == 404
        assert client.post("/mcp", json=_rpc("ping"), headers=auth_header()).status_code == 404
        for path in self.PATHS:
            assert client.get(path).status_code == 404

    @pytest.mark.parametrize("value", ["", "0", "off", "ture", "enable"])
    def test_a_typo_never_turns_it_on(self, client, mcp_env, value):
        mcp_env.setenv("MCP_GATEWAY_ENABLED", value)
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer()).status_code == 404

    def test_no_setting_names_the_provider(self, client, mcp_env):
        # Keycloak is the only sign-in: the switch and the realm are all it needs.
        mcp_env.delenv("SSO_PROVIDER", raising=False)
        assert mcp_gateway.unavailable_reason() is None
        assert _call(client, "ping").status_code == 200

    def test_not_without_the_realm(self, client, mcp_env):
        mcp_env.setenv("KEYCLOAK_ISSUER_URL", "")
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer()).status_code == 404
        assert client.get(self.PATHS[0]).status_code == 404
        assert "KEYCLOAK_ISSUER_URL" in mcp_gateway.unavailable_reason()

    def test_no_client_of_its_own(self, client, mcp_env):
        """The owner's decision: one client for the gateway. The setting
        that once named a second one is not read, and says so at startup."""
        assert mcp_gateway.settings()["client_id"] == SIGN_IN_CLIENT
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_ID", "gateway-mcp")
        assert mcp_gateway.settings()["client_id"] == SIGN_IN_CLIENT and mcp_gateway.unavailable_reason() is None
        assert _call(client, "ping").status_code == 200
        old = _token(aud="gateway-mcp")
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(old)).status_code == 401
        with patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()
        assert "no longer read" in log.warning.call_args.args[0] and not log.error.called
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_ID", SIGN_IN_CLIENT)
        with patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()
        assert not log.warning.called

    def test_a_setting_that_cannot_work_is_said_at_startup_and_stops_nothing(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_ISSUER_URL", "")
        with patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()
        assert log.error.called and not log.info.called
        mcp_env.setenv("MCP_GATEWAY_ENABLED", "")
        with patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()  # off and not asked for: nothing to say
        assert not log.error.called and not log.info.called

    def test_settings_that_cannot_be_read_do_not_stop_the_start(self, mcp_env):
        with patch.object(mcp_gateway, "settings", side_effect=RuntimeError("boom")), \
                patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()  # the lifespan calls this before the database is opened
        assert log.error.called


class TestWhereAClientSignsIn:
    def test_no_token_is_a_401_that_names_the_metadata(self, client, mcp_env):
        r = client.post("/mcp", json=_rpc("initialize"))
        assert r.status_code == 401
        # Never a redirect: an MCP client does not follow one.
        assert r.headers["www-authenticate"] == (
            'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"'
        )

    @pytest.mark.parametrize("path", TestOffUnlessSwitchedOn.PATHS)
    def test_the_metadata_needs_no_credential_and_names_the_realm(self, client, mcp_env, path):
        r = client.get(path)
        assert r.status_code == 200
        assert r.json() == {
            "resource": "http://testserver/mcp",
            "authorization_servers": [ISSUER],
            "bearer_methods_supported": ["header"],
            "resource_name": "LLM Gateway MCP",
        }

    def test_the_public_address_and_the_scopes_are_settings(self, client, mcp_env):
        mcp_env.setenv("MCP_PUBLIC_URL", "https://llm.example.test/mcp/")
        mcp_env.setenv("MCP_SCOPES", "mcp offline_access")
        body = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert body["resource"] == "https://llm.example.test/mcp"
        assert body["scopes_supported"] == ["mcp", "offline_access"]
        r = client.post("/mcp", json=_rpc("initialize"))
        assert 'resource_metadata="https://llm.example.test/.well-known/oauth-protected-resource/mcp"' in (
            r.headers["www-authenticate"]
        )

    def test_it_says_nothing_about_accounts_or_keys(self, client, mcp_env, test_user):
        text = client.get("/.well-known/oauth-protected-resource/mcp").text
        assert test_user.username not in text and "sk-" not in text and "s3cret" not in text


class TestSignIn:
    def test_a_token_for_the_mcp_audience_opens_it(self, client, mcp_env):
        r = _call(client, "ping")
        assert r.status_code == 200 and r.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    def test_the_audience_may_be_one_of_several(self, client, mcp_env):
        r = client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(aud=["account", AUDIENCE])))
        assert r.status_code == 200

    def test_an_api_key_opens_nothing_here(self, client, mcp_env, test_user):
        r = client.post("/mcp", json=_rpc("ping"), headers=auth_header())
        assert r.status_code == 401
        assert 'error="invalid_token"' in r.headers["www-authenticate"]
        assert client.post("/mcp", json=_rpc("ping"), headers={"x-api-key": test_user.api_key}).status_code == 401

    def test_the_sign_ins_own_token_opens_it(self, client, mcp_env):
        """Who holds the gateway's access token is signed in to the gateway:
        a token the gateway's client obtained itself (its ``azp``) is taken
        as one that names it in ``aud`` is, by the web sign-in's own rule."""
        own = _token(azp=SIGN_IN_CLIENT, aud="account")
        assert keycloak.decode(own)["sub"] == "alice"
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(own)).status_code == 200

    def test_a_token_that_opens_it_is_a_web_sign_in(self, mcp_env):
        """One client: the two checks accept the same tokens."""
        for over in ({}, {"azp": SIGN_IN_CLIENT, "aud": "account"}, {"aud": ["account", SIGN_IN_CLIENT, "app-a"]}):
            token = _token(**over)
            assert keycloak.decode(token) is not None and keycloak.decode_for(token, SIGN_IN_CLIENT) is not None

    def test_a_token_of_another_client_is_none(self, client, mcp_env):
        for over in ({"aud": "account"}, {"aud": "gateway-mcp"}, {"aud": "app-a", "azp": "app-a"}):
            assert keycloak.decode(_token(**over)) is None
            assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(**over))).status_code == 401, over

    @pytest.mark.parametrize("over", [
        {"exp": int(time.time()) - 60},
        {"iss": "https://elsewhere.example.test/realms/company"},
        {"typ": "ID"},
        {"preferred_username": None},
        {"aud": None},
    ])
    def test_what_is_refused(self, client, mcp_env, over):
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(**over))).status_code == 401

    def test_signed_by_someone_else(self, client, mcp_env):
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(key=_OTHER_KEY))).status_code == 401

    def test_who_may_use_it_is_who_may_use_the_dashboard(self, client, mcp_env, db_session):
        # The gateway's own read role, read from this token. Roles in other
        # applications are no way in, and nothing is created for the person.
        for roles in ({"app-a": {"roles": ["viewer"]}}, {SIGN_IN_CLIENT: {"roles": ["something"]}}, {}, None):
            r = client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(resource_access=roles)))
            assert r.status_code == 403 and "read" in r.json()["detail"], roles
        assert db_session.exec(select(User).where(User.username == "alice")).first() is None

    def test_the_roles_that_let_a_person_in_are_the_sites_lists(self, client, mcp_env, db_session):
        # One reading of a role's name for every sign-in: ``keycloak.access_of``.
        mcp_env.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        mcp_env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        assert _call(client, "ping").status_code == 403          # the old name left the list
        sub = _token(resource_access={SIGN_IN_CLIENT: {"roles": ["user-subsidiary"]}})
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(sub)).status_code == 200
        assert db_session.exec(select(User).where(User.username == "alice")).one().affiliation == "subsidiary"

    def test_an_admin_is_let_in_as_on_the_web_ui(self, client, mcp_env):
        admin = _token(resource_access={SIGN_IN_CLIENT: {"roles": ["admin"]}})
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(admin)).status_code == 200

    def test_only_the_programs_named_may_bring_a_person(self, client, mcp_env):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", "llm_gateway_tools, chat-web")
        assert _call(client, "ping").status_code == 200
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(azp="chat-web"))).status_code == 200
        r = client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(azp="something-else")))
        assert r.status_code == 403

    def test_a_first_use_creates_the_account_as_a_first_visit_does(self, client, mcp_env, db_session):
        assert _call(client, "ping").status_code == 200
        user = db_session.exec(select(User).where(User.username == "alice")).one()
        assert user.display_name == "Alice Chen" and user.org_code == "RD-7" and not user.is_service_account

    def test_a_token_without_the_department_does_not_empty_it(self, client, mcp_env, db_session):
        db_session.add(User(username="alice", api_key="sk-alice", org_code="RD-7", daily_limit_usd=10))
        db_session.commit()
        r = client.post("/mcp", json=_rpc("ping"), headers=_bearer(_token(org_code=None, name=None)))
        assert r.status_code == 200
        db_session.expire_all()
        assert db_session.exec(select(User).where(User.username == "alice")).one().org_code == "RD-7"

    def test_a_disabled_account_is_refused(self, client, mcp_env, db_session):
        db_session.add(User(username="alice", api_key="sk-alice", daily_limit_usd=10, is_disabled=True))
        db_session.commit()
        r = _call(client, "ping")
        assert r.status_code == 403 and "disabled" in r.json()["detail"].lower()

    def test_nobody_is_a_service_account(self, client, mcp_env, db_session):
        db_session.add(User(username="alice", api_key="sk-app", daily_limit_usd=10, is_service_account=True))
        db_session.commit()
        assert _call(client, "ping").status_code == 403

    def test_nothing_is_billed_and_no_key_use_is_stamped(self, client, mcp_env, db_session):
        from app.models.schema import UsageLog

        _tool(client, "gateway__whoami")
        assert db_session.exec(select(UsageLog)).all() == []
        assert db_session.exec(select(User).where(User.username == "alice")).one().api_key_last_used_at is None


class TestMessages:
    def test_initialize_offers_tools_and_no_session(self, client, mcp_env):
        r = _call(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
        result = r.json()["result"]
        assert result["protocolVersion"] == "2025-06-18"
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"]["name"] == "llm-gateway"
        # Stateless: no session to keep on one of several workers.
        assert "mcp-session-id" not in r.headers
        assert r.headers["content-type"].startswith("application/json")

    def test_a_revision_it_does_not_know_is_answered_with_its_newest(self, client, mcp_env):
        result = _call(client, "initialize", {"protocolVersion": "2099-01-01"}).json()["result"]
        assert result["protocolVersion"] == mcp_gateway.PROTOCOL_VERSIONS[0]

    def test_a_notification_gets_no_body(self, client, mcp_env):
        r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=_bearer())
        assert r.status_code == 202 and r.content == b""

    def test_the_stream_of_server_messages_is_not_offered(self, client, mcp_env):
        assert client.get("/mcp", headers=_bearer()).status_code == 405
        assert client.delete("/mcp", headers=_bearer()).status_code == 405

    def test_an_unknown_method(self, client, mcp_env):
        body = _call(client, "resources/list").json()
        assert body["error"]["code"] == mcp_gateway.METHOD_NOT_FOUND and body["id"] == 1

    def test_the_methods_answered_are_the_ones_the_module_names(self, client, mcp_env):
        # mcp_gateway.METHODS is what docs/ontology lists as answered: each
        # must be, and a method beside them (resources, prompts) must not.
        assert mcp_gateway.METHODS == ("initialize", "ping", "tools/list", "tools/call")
        for method in mcp_gateway.METHODS:
            params = {"name": META[1]} if method == "tools/call" else None
            assert "result" in _call(client, method, params).json(), method
        for method in ("resources/list", "prompts/list", "sampling/createMessage", "tools"):
            assert _call(client, method).json()["error"]["code"] == mcp_gateway.METHOD_NOT_FOUND, method

    def test_a_body_that_is_not_json(self, client, mcp_env):
        r = client.post("/mcp", content=b"{not json", headers={**_bearer(), "Content-Type": "application/json"})
        assert r.status_code == 400 and r.json()["error"]["code"] == mcp_gateway.PARSE_ERROR

    @pytest.mark.parametrize("message", [
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        {"id": 1, "method": "ping"},
        "ping",
        {"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"},
    ])
    def test_what_is_not_one_message(self, client, mcp_env, message):
        body = client.post("/mcp", json=message, headers=_bearer()).json()
        assert body["error"]["code"] == mcp_gateway.INVALID_REQUEST

    def test_params_must_be_an_object(self, client, mcp_env):
        body = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": ["x"]}, headers=_bearer(),
        ).json()
        assert body["error"]["code"] == mcp_gateway.INVALID_PARAMS and body["id"] == 7

    def test_too_large_a_body(self, client, mcp_env):
        r = client.post("/mcp", json=_rpc("ping", {"pad": "x" * 1_000_001}), headers=_bearer())
        assert r.status_code == 413

    def test_a_body_is_not_read_past_the_limit(self, client, mcp_env):
        # The proxy in front allows the model API's large bodies.
        sent = []

        def chunks():
            for _ in range(40):
                sent.append(1)
                yield b"x" * 100_000

        r = client.post("/mcp", content=chunks(), headers=_bearer())
        assert r.status_code == 413

    def test_an_unknown_tool_is_not_logged_under_the_name_sent(self, client, mcp_env):
        with patch.object(mcp_gateway, "logger") as log:
            body = _call(client, "tools/call", {"name": "x\ninjected", "arguments": {}}).json()
            inner = _tool(client, "y\ninjected")
        assert body["error"]["code"] == mcp_gateway.INVALID_PARAMS
        assert inner["isError"] is True
        logged = json.dumps([c.args for c in log.info.call_args_list])
        assert "injected" not in logged and logged.count("tool=unknown") == 2


class TestMetaTools:
    """A client is listed the gateway's own three tools, however many data
    sources there are: it finds a source's tool and calls it through them."""

    def test_a_client_is_listed_the_three_and_no_sources_tool(self, client, mcp_env):
        tools = _call(client, "tools/list").json()["result"]["tools"]
        assert [t["name"] for t in tools] == list(META)
        for tool in tools:
            assert tool["description"] and tool["inputSchema"]["type"] == "object"
            # A client's tool name is at most 64 characters, prefix included.
            assert len(tool["name"]) <= 40
            # What a client keeps of a description.
            assert len(tool["description"]) < 4096
        assert all(t["annotations"]["readOnlyHint"] is True for t in tools)   # no server is registered

    def test_the_list_does_not_grow_with_the_sources(self, client, mcp_env):
        before = _call(client, "tools/list").json()["result"]["tools"]
        many = [mcp_gateway.Source(id=f"app-{n}", title=f"App {n}", description="x" * 300) for n in range(200)]
        with patch.object(mcp_gateway, "sources_for", return_value=many):
            after = _call(client, "tools/list").json()["result"]["tools"]
            told = _call(client, "initialize", {}).json()["result"]["instructions"]
        assert after == before
        assert "app-7" not in told and len(told) < 4096

    def test_the_model_is_told_where_its_sources_are_listed(self, client, mcp_env):
        search = _call(client, "tools/list").json()["result"]["tools"][0]["description"]
        told = _call(client, "initialize", {}).json()["result"]["instructions"]
        for text in (search, told):
            assert "call gateway__list_sources first" in text
        assert "gateway__search_tools" in told and "gateway__call_tool" in told

    def test_the_sources(self, client, mcp_env):
        result = _tool(client, "gateway__list_sources")
        assert result["isError"] is False
        (source,) = result["structuredContent"]["sources"]
        assert source["id"] == "gateway" and source["tools"] == 2 and source["description"]

    @pytest.mark.parametrize("query, first", [
        ("who am i", "gateway__whoami"),
        ("exchange token for an application", "gateway__exchange_check"),
        ("WHOAMI", "gateway__whoami"),
    ])
    def test_a_search_finds_the_tool_by_what_it_does(self, client, mcp_env, query, first):
        found = _tool(client, "gateway__search_tools", {"query": query})["structuredContent"]
        assert found["tools"][0]["name"] == first
        tool = found["tools"][0]
        # Everything a model needs to call it, in the result itself.
        assert tool["source"] == "gateway" and tool["description"] and tool["inputSchema"]["type"] == "object"
        assert "gateway__call_tool" in found["hint"]

    def test_a_question_in_chinese_finds_by_the_sources_keywords(self, client, mcp_env):
        found = _tool(client, "gateway__search_tools", {"query": "檢查我的登入身分"})["structuredContent"]
        assert {t["name"] for t in found["tools"]} == {"gateway__whoami", "gateway__exchange_check"}
        assert mcp_gateway._terms("查詢訂單 orders") == ["orders", "查詢", "詢訂", "訂單"]

    def test_nothing_found_says_what_to_try(self, client, mcp_env):
        result = _tool(client, "gateway__search_tools", {"query": "payroll spreadsheets"})
        assert result["isError"] is False
        assert result["structuredContent"]["tools"] == [] and result["structuredContent"]["matches"] == 0
        assert "gateway__list_sources" in result["structuredContent"]["hint"]

    def test_one_sources_tools_and_no_more_than_asked(self, client, mcp_env):
        listed = _tool(client, "gateway__search_tools", {"source": "gateway"})["structuredContent"]
        assert [t["name"] for t in listed["tools"]] == ["gateway__exchange_check", "gateway__whoami"]
        one = _tool(client, "gateway__search_tools", {"source": "gateway", "limit": 1})["structuredContent"]
        assert len(one["tools"]) == 1 and one["matches"] == 2 and "More tools matched" in one["hint"]

    def test_a_source_that_is_not_the_callers_is_as_one_that_does_not_exist(self, client, mcp_env):
        # A search must not tell which systems there are.
        hidden = mcp_gateway.Tool(
            name="app-b__read", title="Read", description="Read App B", input_schema={"type": "object"},
            run=mcp_gateway._whoami, source="app-b",
        )
        with patch.object(mcp_gateway, "DIAGNOSTIC_TOOLS", mcp_gateway.DIAGNOSTIC_TOOLS + (hidden,)):
            not_mine = _tool(client, "gateway__search_tools", {"query": "read", "source": "app-b"})
            no_such = _tool(client, "gateway__search_tools", {"query": "read", "source": "nowhere"})
            everywhere = _tool(client, "gateway__search_tools", {"query": "read app b"})
            called = _tool(client, "app-b__read")
        assert not_mine["isError"] is True and not_mine["structuredContent"] == no_such["structuredContent"]
        assert "app-b__read" not in json.dumps(everywhere)
        assert called["isError"] is True and called["structuredContent"]["error"] == "unknown_tool"

    @pytest.mark.parametrize("arguments", [
        {}, {"query": "  "}, {"query": 7}, {"query": "x" * 201}, {"query": "a", "limit": 0},
        {"query": "a", "limit": 11}, {"query": "a", "limit": True}, {"query": "a", "source": 3},
    ])
    def test_a_search_that_cannot_be_made(self, client, mcp_env, arguments):
        body = _call(client, "tools/call", {"name": "gateway__search_tools", "arguments": arguments}).json()
        assert body["error"]["code"] == mcp_gateway.INVALID_PARAMS

    def test_a_found_tool_is_called_through_the_call_tool(self, client, mcp_env):
        result = _tool(client, "gateway__whoami")
        assert result["isError"] is False and result["structuredContent"]["username"] == "alice"

    def test_a_sources_tool_is_not_called_by_its_own_name(self, client, mcp_env):
        # It is not in the list a client was given, so it is no tool there.
        body = _call(client, "tools/call", {"name": "gateway__whoami", "arguments": {}}).json()
        assert body["error"]["code"] == mcp_gateway.INVALID_PARAMS

    def test_a_tool_that_is_not_there_is_a_result_the_model_can_read(self, client, mcp_env):
        for name in ("app-a__search", "gateway__call_tool", "gateway__search_tools", ""):
            result = _tool(client, "gateway__call_tool", {"name": name})
            assert result["isError"] is True, name
            assert result["structuredContent"]["error"] == "unknown_tool"
            assert "gateway__search_tools" in result["structuredContent"]["message"]

    def test_arguments_the_tool_refuses_come_back_as_its_error(self, client, mcp_env):
        result = _tool(client, "gateway__exchange_check", {})
        assert result["isError"] is True and result["structuredContent"]["error"] == "invalid_arguments"
        assert "audience" in result["structuredContent"]["message"]

    @pytest.mark.parametrize("arguments", [{}, {"name": 7}, {"name": "gateway__whoami", "arguments": []}])
    def test_a_call_that_names_no_tool(self, client, mcp_env, arguments):
        body = _call(client, "tools/call", {"name": "gateway__call_tool", "arguments": arguments}).json()
        assert body["error"]["code"] == mcp_gateway.INVALID_PARAMS

    def test_the_log_names_the_tool_that_ran_once(self, client, mcp_env):
        with patch.object(mcp_gateway, "logger") as log:
            _tool(client, "gateway__whoami")
            _tool(client, "gateway__search_tools", {"query": "secret question"})
        lines = [" ".join(str(a) for a in c.args) for c in log.info.call_args_list]
        assert len(lines) == 2
        assert "gateway__whoami" in lines[0] and "gateway__call_tool" not in lines[0]
        # A search is logged by its name, never by what was asked.
        assert "gateway__search_tools" in lines[1] and "secret" not in json.dumps(lines)

    def test_the_diagnostic_tools_can_be_taken_out(self, client, mcp_env):
        mcp_env.setenv("MCP_DIAGNOSTIC_TOOLS", "off")
        assert [t["name"] for t in _call(client, "tools/list").json()["result"]["tools"]] == list(META)
        assert _tool(client, "gateway__list_sources")["structuredContent"] == {"sources": []}
        assert _tool(client, "gateway__search_tools", {"query": "who am i"})["structuredContent"]["tools"] == []
        assert _tool(client, "gateway__whoami")["structuredContent"]["error"] == "unknown_tool"


class TestWhoami:
    def test_what_the_gateway_read_from_the_sign_in(self, client, mcp_env):
        held = _token(azp=AUDIENCE, aud=["app-a", "app-c"], resource_access={
            SIGN_IN_CLIENT: {"roles": ["read"]}, "account": {"roles": ["view-profile"]},   # Keycloak's own: not shown
            "app-a": {"roles": ["viewer"]}, "app-c": {"roles": ["editor"]}})
        with _keycloak_answers(200, {"access_token": held, "expires_in": 300}) as post:
            result = _tool(client, "gateway__whoami")
        assert "audience" not in post.call_args.args[1]
        seen = result["structuredContent"]
        assert result["isError"] is False and held not in json.dumps(result)
        assert seen["username"] == "alice" and seen["signed_in_through"] == TOOLS
        assert seen["token_audiences"] == [AUDIENCE] and seen["gateway_audience"] == AUDIENCE
        # Asked of Keycloak: the person's own token carries only the gateway's role.
        assert seen["application_roles"] == {"app-a": ["viewer"], "app-c": ["editor"]}
        assert seen["gateway_roles"] == ["read"]
        assert 0 < seen["token_expires_in_s"] <= 300
        assert json.loads(result["content"][0]["text"]) == seen

    def test_roles_keycloak_did_not_say_are_not_told_as_none(self, client, mcp_env):
        with _keycloak_answers(400, {"error": "invalid_request", "error_description": "Invalid token"}):
            seen = _tool(client, "gateway__whoami")["structuredContent"]
        assert seen["application_roles"] is None and seen["application_roles_error"] == "invalid_request"

    def test_the_token_is_never_part_of_an_answer_or_a_log_line(self, client, mcp_env):
        token = _token()
        with patch.object(mcp_gateway, "logger") as log:
            r = client.post(
                "/mcp", json=_rpc("tools/call", _through("gateway__whoami")), headers=_bearer(token),
            )
        assert token not in r.text
        assert token not in json.dumps([[str(a) for a in c.args] for c in log.method_calls])
        assert token not in repr(mcp_gateway.caller_from({"sub": "alice"}, token))


def _exchanged(**over) -> str:
    """What Keycloak gives back: a token for the application, asked for by the gateway."""
    return _token(azp=AUDIENCE, aud="app-a", resource_access={"app-a": {"roles": ["viewer"]}}, **over)


def _keycloak_answers(status: int, body: dict):
    return patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(status, json=body))


class TestExchangeCheck:
    def test_the_request_is_rfc_8693_as_the_gateways_own_client(self, client, mcp_env):
        token = _token()
        with _keycloak_answers(200, {"access_token": _exchanged(), "expires_in": 300}) as post:
            client.post(
                "/mcp", headers=_bearer(token),
                json=_rpc("tools/call", _through("gateway__exchange_check", {"audience": "app-a"})),
            )
        url, data, ca_file = post.call_args.args
        assert url == f"{ISSUER}/protocol/openid-connect/token" and ca_file == ""
        assert data == {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "client_id": AUDIENCE,
            "client_secret": "s3cret-of-the-gateway",
            "subject_token": token,
            "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "audience": "app-a",
        }

    def test_what_the_application_would_be_shown(self, client, mcp_env):
        second = _exchanged()
        with _keycloak_answers(200, {"access_token": second, "expires_in": 300}):
            result = _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        seen = result["structuredContent"]
        assert result["isError"] is False
        assert seen["exchanged"] is True and seen["username"] == "alice"
        assert seen["issued_to"] == AUDIENCE and seen["token_audiences"] == ["app-a"]
        assert seen["roles"] == ["viewer"]
        # Neither token leaves the gateway, and neither does its secret.
        text = json.dumps(result)
        assert second not in text and "s3cret" not in text and "access_token" not in text

    def test_a_refusal_is_keycloaks_two_fields_and_nothing_else(self, client, mcp_env):
        refusal = {"error": "invalid_request", "error_description": "Requested audience not available: app-b",
                   "debug": "internal-host-17"}
        with _keycloak_answers(400, refusal):
            result = _tool(client, "gateway__exchange_check", {"audience": "app-b"})
        assert result["isError"] is True
        assert result["structuredContent"] == {
            "exchanged": False, "audience": "app-b", "error": "invalid_request",
            "error_description": "Requested audience not available: app-b",
        }

    def test_keycloak_unreachable_names_the_kind_of_failure_only(self, client, mcp_env):
        boom = httpx.ConnectError("connection refused to https://keycloak.internal:8443")
        with patch.object(mcp_gateway, "_post_token", side_effect=boom):
            result = _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        seen = result["structuredContent"]
        assert result["isError"] is True and seen["error"] == "unreachable"
        assert "ConnectError" in seen["error_description"] and "keycloak.internal" not in json.dumps(result)

    def test_a_reply_that_is_no_token(self, client, mcp_env):
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(502, text="<html>bad gateway</html>")):
            result = _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        assert result["isError"] is True and result["structuredContent"]["error"] == "http_502"
        assert "html" not in json.dumps(result)

    def test_without_the_secret_it_says_so_and_asks_nobody(self, client, mcp_env):
        mcp_env.setenv("KEYCLOAK_CLIENT_SECRET", "")
        with patch.object(mcp_gateway, "_post_token") as post:
            result = _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        assert not post.called
        assert result["isError"] is True and result["structuredContent"]["error"] == "not_configured"

    def test_the_secret_is_the_gateway_clients_under_its_name(self, client, mcp_env):
        """The secret is KEYCLOAK_CLIENT_SECRET, beside KEYCLOAK_CLIENT_ID. The
        name it had while MCP had a client of its own is not read (what a site
        has there is that client's secret), and startup says so without it."""
        assert mcp_gateway.settings()["client_secret"] == "s3cret-of-the-gateway"
        mcp_env.setenv("KEYCLOAK_CLIENT_SECRET", "")
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_SECRET", "s3cret-of-gateway-mcp")
        assert mcp_gateway.settings()["client_secret"] == ""
        with patch.object(mcp_gateway, "_post_token") as post:
            result = _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        assert not post.called and result["structuredContent"]["error"] == "not_configured"
        with patch.object(mcp_gateway, "logger") as log:
            mcp_gateway.log_status()
        said = log.warning.call_args.args
        assert "MCP_KEYCLOAK_CLIENT_SECRET" in said and "no longer read" in said[0] and "not set" in said[-1]
        assert "s3cret-of-gateway-mcp" not in repr(log.mock_calls)

    @pytest.mark.parametrize("arguments", [{}, {"audience": ""}, {"audience": 7}, {"audience": "x" * 201}])
    def test_the_audience_must_be_named(self, client, mcp_env, arguments):
        with patch.object(mcp_gateway, "_post_token") as post:
            result = _tool(client, "gateway__exchange_check", arguments)
        assert result["isError"] is True and result["structuredContent"]["error"] == "invalid_arguments"
        assert not post.called

    def test_the_token_endpoint_follows_the_address_the_keys_are_read_at(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_JWKS_URL", "http://keycloak.internal:8080/realms/company/protocol/openid-connect/certs")
        assert mcp_gateway.settings()["token_url"] == (
            "http://keycloak.internal:8080/realms/company/protocol/openid-connect/token"
        )
        mcp_env.setenv("MCP_KEYCLOAK_TOKEN_URL", "https://other.example.test/token")
        assert mcp_gateway.settings()["token_url"] == "https://other.example.test/token"

    def test_the_call_to_keycloak_has_threads_of_its_own(self, client, mcp_env):
        # Off the event loop, and on neither pool the rest of the gateway
        # depends on: a Keycloak that hangs must stall MCP and nothing else
        # (the usage rows are written on asyncio's default executor).
        import threading

        seen = {}

        def post(url, data, ca_file):
            seen["on_loop"] = keycloak._on_event_loop()
            seen["thread"] = threading.current_thread().name
            return httpx.Response(200, json={"access_token": _exchanged(), "expires_in": 300})

        with patch.object(mcp_gateway, "_post_token", side_effect=post):
            _tool(client, "gateway__exchange_check", {"audience": "app-a"})
        assert seen["on_loop"] is False and seen["thread"].startswith("mcp-exchange")
        assert mcp_gateway._exchange_pool._max_workers == mcp_gateway._EXCHANGE_THREADS <= 8


class TestWiring:
    ROOT = Path(__file__).resolve().parents[1]

    def _imports(self, relative: str) -> set[str]:
        tree = ast.parse((self.ROOT / relative).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names |= {node.module} | {f"{node.module}.{alias.name}" for alias in node.names}
        return names

    def test_the_service_knows_no_request_no_router_and_no_billing(self):
        imports = self._imports("app/services/mcp_gateway.py")
        assert not any(name.startswith(("fastapi", "starlette", "app.routers")) for name in imports)
        assert "app.services.billing" not in imports and "app.core.deps" not in imports

    def test_the_route_signs_in_by_token_and_by_nothing_else(self):
        from fastapi.routing import iter_route_contexts

        from app.core import deps
        from app.main import app
        from app.routers import mcp_api

        def calls(dependant) -> set:
            return {dependant.call} | {c for d in dependant.dependencies for c in calls(d)}

        found = {
            context.path: calls(context.dependant)
            for context in iter_route_contexts(app.routes) if context.path == "/mcp"
        }
        assert list(found) == ["/mcp"]
        assert mcp_api.get_mcp_caller in found["/mcp"]
        # No key opens it: neither of the two API-key dependencies is on the route.
        assert not found["/mcp"] & {deps.get_current_user, deps.get_account_user}

    def test_one_token_for_the_gateway(self, client, mcp_env, test_user):
        """The token that opens MCP is the gateway's sign-in: it reads the
        account endpoints and gets the key at ``POST /auth/api-key``, as any
        sign-in does, and calls a model only where API tokens are on."""
        from app.core import auth

        token = _token(preferred_username="testuser")
        assert client.post("/mcp", json=_rpc("ping"), headers=_bearer(token)).status_code == 200
        with patch("app.core.auth._decode_jwt", _REAL_DECODE):
            assert auth._decode_jwt(token)["sub"] == "testuser"
            assert client.get("/v1/me", headers=_bearer(token)).json()["username"] == "testuser"
            assert client.post("/auth/api-key", headers=_bearer(token)).json()["api_key"] == test_user.api_key
            assert client.get("/v1/models", headers=_bearer(token)).status_code == 401
            mcp_env.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
            assert client.get("/v1/models", headers=_bearer(token)).status_code == 200

    def test_every_route_without_a_credential_is_in_the_one_module(self):
        from fastapi.routing import iter_route_contexts

        from app.main import app

        homes = {
            context.path: context.route.endpoint.__module__
            for context in iter_route_contexts(app.routes) if "well-known" in context.path
        }
        assert len(homes) == 2 and set(homes.values()) == {"app.routers.health_api"}
