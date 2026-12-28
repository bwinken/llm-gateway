"""MCP servers behind the MCP gateway (beta): who finds and calls a
registered server's tools, what is sent to it, and what happens when it or
Keycloak does not answer (app/services/mcp_downstream.py, and the part of
app/services/mcp_gateway.py that uses it).

The servers are fakes behind httpx's own mock transport, so the gateway's
real client code runs against them; Keycloak's token endpoint is replaced.
Tokens are really signed and really verified."""

from __future__ import annotations

import ast
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import jwt as pyjwt
import pytest

from app.services import mcp_downstream, mcp_gateway, mcp_servers

from .test_mcp_gateway import AUDIENCE, META, _bearer, _call, _rpc, _token, _tool, mcp_env  # noqa: F401

REGISTRY = '''
[servers.app-a]
url = "https://app-a.internal.test/mcp"
audience = "app-a"

[servers.app-b]
url = "https://app-b.internal.test/mcp"
audience = "app-b"
'''

ORDERS = {
    "name": "search_orders",
    "title": "Search orders",
    "description": "查某個客戶的訂單。Find a customer's orders by customer name.",
    "inputSchema": {"type": "object", "properties": {"customer": {"type": "string"}}, "required": ["customer"]},
    "annotations": {"readOnlyHint": True},
}
SHIP = {
    "name": "create_shipment",
    "description": "Create a shipment for an order.",
    "inputSchema": {"type": "object", "properties": {"order": {"type": "string"}}},
}
FOUND = {
    "content": [{"type": "text", "text": "2 orders for ACME"}],
    "structuredContent": {"orders": [{"id": "SO-1"}, {"id": "SO-2"}]},
    "isError": False,
}


class FakeServer:
    """An MCP server as the contract asks for it: stateless, one JSON answer
    per POST. ``script`` may answer a message itself (a response, or an
    exception to raise)."""

    def __init__(self, tools=(ORDERS, SHIP), title="App A 知識庫", instructions="客戶、訂單與出貨紀錄。", name="app-a-mcp"):
        self.tools = list(tools)
        self.info = {"name": name, **({"title": title} if title else {})}
        self.instructions = instructions
        self.result = dict(FOUND)
        self.requests: list[dict] = []
        self.script = None
        # Requests that are no MCP message (a GET of the address), and what
        # they are answered: a response, or an exception to raise.
        self.gets: list[dict] = []
        self.get_answer: httpx.Response | Exception = httpx.Response(405)

    def sent(self, method: str) -> list[dict]:
        return [request for request in self.requests if request["method"] == method]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.gets.append({"headers": dict(request.headers), "url": str(request.url)})
            if isinstance(self.get_answer, Exception):
                raise self.get_answer
            return self.get_answer
        message = json.loads(request.content)
        self.requests.append({
            "method": message.get("method"), "params": message.get("params"),
            "headers": dict(request.headers), "raw": request.content.decode(),
        })
        if self.script is not None:
            answer = self.script(message, request)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return answer
        method = message["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": self.info}
            if self.instructions:
                result["instructions"] = self.instructions
        elif method == "tools/list":
            result = {"tools": self.tools}
        else:
            result = self.result
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def _answer(message: dict, result: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def _only(method: str, answer):
    """A script that answers ``method`` with ``answer`` and leaves the rest."""
    return lambda message, request: answer if message["method"] == method else None


@pytest.fixture
def behind(mcp_env, tmp_path):  # noqa: F811
    """The gateway with two servers registered. The tests' caller (alice)
    holds a role in app-a's client and none in app-b's."""
    servers = {"app-a.internal.test": FakeServer(), "app-b.internal.test": FakeServer(title="App B", name="app-b")}
    exchanges: list[dict] = []       # for one application's token
    asked: list[dict] = []           # for the person's roles: no audience
    keycloak_says: dict = {}
    # What a person holds in the applications, which their own token does not say
    # (someone not named here: what their token does say, as a web sign-in's).
    held = {name: {"app-a": ["viewer"], "app-c": ["editor"]} for name in ("alice", "bob")}

    def transport(request: httpx.Request) -> httpx.Response:
        return servers[request.url.host].handle(request)

    def post_token(url, data, ca_file):
        (exchanges if "audience" in data else asked).append(dict(data))
        if keycloak_says.get("raise"):
            raise keycloak_says["raise"]
        if "audience" in data and keycloak_says.get("raise_exchange"):
            raise keycloak_says["raise_exchange"]
        if "audience" in data and keycloak_says.get("refuse_exchange"):
            return httpx.Response(400, json={"error": keycloak_says["refuse_exchange"], "error_description": "no"})
        if keycloak_says.get("refuse"):
            return httpx.Response(400, json={"error": keycloak_says["refuse"], "error_description": "no"})
        claims = pyjwt.decode(data["subject_token"], options={"verify_signature": False})
        who = claims["preferred_username"]
        if "audience" not in data:
            roles = held.get(who) or {c: r["roles"] for c, r in claims["resource_access"].items() if c != AUDIENCE}
            return httpx.Response(200, json={"expires_in": 300, "access_token": _token(
                azp=AUDIENCE, aud=[*roles, "account"], preferred_username=who, jti="every-application",
                resource_access={AUDIENCE: {"roles": ["read"]}, **{c: {"roles": r} for c, r in roles.items()}})})
        token = _token(azp=AUDIENCE, aud=data["audience"], preferred_username=who,
                       resource_access={data["audience"]: {"roles": ["viewer"]}}, jti=f"t2-{len(exchanges)}")
        return httpx.Response(200, json={"access_token": token, "expires_in": keycloak_says.get("expires_in", 300)})

    path = tmp_path / "mcp_servers.toml"

    def register(text: str) -> None:
        path.write_text(text, encoding="utf-8")
        mcp_servers.reset_cache()

    with patch.object(mcp_servers, "SERVERS_PATH", path), \
            patch.object(mcp_downstream, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport))), \
            patch.object(mcp_gateway, "_post_token", side_effect=post_token):
        register(REGISTRY)
        yield SimpleNamespace(
            a=servers["app-a.internal.test"], b=servers["app-b.internal.test"], servers=servers,
            exchanges=exchanges, asked=asked, held=held, keycloak=keycloak_says, register=register,
        )
    mcp_servers.reset_cache()


def _as(client, username: str, name: str, arguments: dict | None = None, **claims) -> dict:
    """A tool call as another person than the default caller."""
    token = _token(preferred_username=username, sub=f"sub-{username}", **claims)
    params = {"name": name, "arguments": arguments or {}} if name in META else \
        {"name": "gateway__call_tool", "arguments": {"name": name, "arguments": arguments or {}}}
    r = client.post("/mcp", json=_rpc("tools/call", params), headers=_bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _sources(client) -> dict:
    return {s["id"]: s for s in _tool(client, "gateway__list_sources")["structuredContent"]["sources"]}


def _search(client, query: str, **more) -> dict:
    return _tool(client, "gateway__search_tools", {"query": query, **more})["structuredContent"]


class TestWhoFindsWhat:
    def test_a_person_with_a_role_finds_the_servers_tools(self, client, behind):
        sources = _sources(client)
        assert set(sources) == {"gateway", "app-a"}
        # What the server says of itself, since the registry says nothing.
        assert sources["app-a"]["title"] == "App A 知識庫" and sources["app-a"]["description"] == "客戶、訂單與出貨紀錄。"
        assert sources["app-a"]["tools"] == 2 and "note" not in sources["app-a"]
        found = _search(client, "orders")
        (tool,) = [t for t in found["tools"] if t["source"] == "app-a" and "orders" in t["name"]]
        assert tool["name"] == "app-a__search_orders" and tool["inputSchema"] == ORDERS["inputSchema"]
        assert tool["description"] == ORDERS["description"] and "not_loaded" not in found
        # A Chinese question finds it by its Chinese description.
        assert _search(client, "訂單")["tools"][0]["name"] == "app-a__search_orders"

    def test_a_person_without_a_role_sees_nothing_of_it(self, client, behind):
        # alice holds no role in app-b's client.
        assert "app-b" not in _sources(client)
        assert "app-b" not in json.dumps(_search(client, "app-b read orders"), ensure_ascii=False)
        assert "app-b" not in _call(client, "initialize", {}).json()["result"]["instructions"]
        not_mine = _tool(client, "gateway__search_tools", {"query": "orders", "source": "app-b"})
        no_such = _tool(client, "gateway__search_tools", {"query": "orders", "source": "nowhere"})
        assert not_mine["isError"] is True and not_mine == no_such
        called = _tool(client, "app-b__search_orders", {"customer": "ACME"})
        assert called["isError"] is True and called["structuredContent"]["error"] == "unknown_tool"
        assert called == _tool(client, "nowhere__search_orders")
        # Nothing reached the server, and no token for it was asked for.
        assert behind.b.requests == []
        assert "app-b" not in [exchange["audience"] for exchange in behind.exchanges]

    def test_a_role_in_that_application_is_what_opens_it(self, client, behind):
        behind.held["bob"] = {"app-b": ["viewer"]}
        result = _as(client, "bob", "gateway__list_sources")
        assert {s["id"] for s in result["structuredContent"]["sources"]} == {"gateway", "app-b"}

    def test_the_registry_can_name_the_roles_that_count(self, client, behind):
        behind.register(REGISTRY + 'roles = ["viewer"]\n\n[servers.app-c]\nurl = "https://app-a.internal.test/mcp"\n'
                        'audience = "app-c"\nroles = ["admin"]\n')
        # app-b roles = viewer (alice has none there); app-c wants admin, alice is an editor.
        assert set(_sources(client)) == {"gateway", "app-a"}
        assert _tool(client, "app-c__search_orders")["structuredContent"]["error"] == "unknown_tool"

    def test_a_server_that_is_switched_off_is_not_there(self, client, behind):
        behind.register(REGISTRY.replace('audience = "app-a"', 'audience = "app-a"\nenabled = false'))
        assert set(_sources(client)) == {"gateway"}
        assert _tool(client, "app-a__search_orders")["structuredContent"]["error"] == "unknown_tool"
        assert behind.a.requests == []

    def test_what_the_admin_wrote_comes_before_what_the_server_says(self, client, behind):
        behind.register(REGISTRY.replace(
            'audience = "app-a"', 'audience = "app-a"\ntitle = "訂單系統"\ndescription = "查訂單用。"\nkeywords = ["shipment-tracker"]',
        ))
        source = _sources(client)["app-a"]
        assert source["title"] == "訂單系統" and source["description"] == "查訂單用。"
        # The admin's keywords find the server's tools.
        assert {t["source"] for t in _search(client, "shipment-tracker")["tools"]} == {"app-a"}

    def test_connecting_and_listing_ask_no_server_anything(self, client, behind):
        instructions = _call(client, "initialize", {}).json()["result"]["instructions"]
        listed = _call(client, "tools/list").json()["result"]["tools"]
        assert [tool["name"] for tool in listed] == list(META)
        assert behind.a.requests == [] and behind.exchanges == [] and behind.asked == []
        assert "app-a" not in instructions and "app-a" not in listed[0]["description"]
        assert "gateway__list_sources" in instructions

    def test_the_tool_list_does_not_grow_with_the_servers(self, client, behind):
        behind.register("".join(
            f'[servers.app-{n}]\nurl = "https://app-a.internal.test/mcp"\naudience = "app-{n}"\n' for n in range(25)
        ))
        behind.held["alice"] = {f"app-{n}": ["viewer"] for n in range(25)}
        listed = _call(client, "tools/list").json()["result"]["tools"]
        assert [tool["name"] for tool in listed] == list(META) and "app-7" not in listed[0]["description"]
        # However many applications, one question to Keycloak says which are the person's.
        assert len(_sources(client)) == 26 and len(behind.asked) == 1

    def test_calling_can_change_something_once_a_server_is_there(self, client, behind):
        def read_only():
            tools = {t["name"]: t for t in _call(client, "tools/list").json()["result"]["tools"]}
            return tools["gateway__call_tool"]["annotations"]["readOnlyHint"]

        assert read_only() is False
        behind.register("")
        assert read_only() is True          # the gateway's own tools only


class TestWhatKeycloakSaysTheyHold:
    """The roles in the applications are asked of Keycloak, once for all of
    them: the person's own token carries none (``_claims``)."""

    def _is_let_in(self, client) -> bool:
        return _tool(client, "app-a__search_orders", {"customer": "ACME"}) == FOUND

    def test_one_question_without_an_audience_with_the_persons_token(self, client, behind):
        assert self._is_let_in(client)
        (asked,) = behind.asked
        assert "audience" not in asked and asked["client_id"] == AUDIENCE
        assert pyjwt.decode(asked["subject_token"], options={"verify_signature": False})["preferred_username"] == "alice"

    def test_roles_in_the_persons_own_token_open_nothing(self, client, behind):
        behind.held["alice"] = {"app-c": ["editor"]}
        token = _token(resource_access={AUDIENCE: {"roles": ["read"]}, "app-a": {"roles": ["viewer"]}})
        r = client.post("/mcp", headers=_bearer(token), json=_rpc("tools/call", {
            "name": "gateway__call_tool", "arguments": {"name": "app-a__search_orders", "arguments": {}}}))
        assert r.json()["result"]["structuredContent"]["error"] == "unknown_tool" and behind.a.requests == []

    def test_a_role_taken_away_or_given_counts_within_the_time(self, client, behind):
        with patch.object(mcp_gateway, "ROLES_TTL_S", 0.0):
            assert self._is_let_in(client)
            behind.held["alice"] = {"app-c": ["editor"]}
            # The token kept for app-a is still good; the person may not use it any more.
            assert _tool(client, "app-a__search_orders")["structuredContent"]["error"] == "unknown_tool"
            behind.held["alice"] = {"app-a": ["viewer"]}
            assert self._is_let_in(client)

    def test_the_answer_is_kept_for_that_person_only(self, client, behind):
        for _ in range(3):
            _sources(client)
        assert len(behind.asked) == 1
        behind.held["bob"] = {"app-b": ["viewer"]}
        result = _as(client, "bob", "gateway__list_sources")
        assert {s["id"] for s in result["structuredContent"]["sources"]} == {"gateway", "app-b"}
        assert len(behind.asked) == 2

    def test_the_token_that_every_application_takes_goes_nowhere(self, client, behind):
        with patch.object(mcp_gateway, "logger") as log:
            said = json.dumps([_sources(client), _tool(client, "app-a__search_orders"), _tool(client, "gateway__whoami")])
        sent = [r["headers"]["authorization"].removeprefix("Bearer ") for r in behind.a.requests]
        assert sent
        for token in sent:
            assert pyjwt.decode(token, options={"verify_signature": False})["aud"] == "app-a"
        assert "eyJ" not in said and "eyJ" not in str(log.mock_calls)
        assert "eyJ" not in str(mcp_gateway._roles_kept)
        assert {audience for _who, audience in mcp_downstream._tokens} == {"app-a"}

    @pytest.mark.parametrize("fault", [{"raise": httpx.ConnectError("sso.internal")}, {"refuse": "invalid_request"}])
    def test_no_answer_is_not_told_as_no_access(self, client, behind, fault):
        behind.keycloak.update(fault)
        listed = _tool(client, "gateway__list_sources")["structuredContent"]
        found = _search(client, "orders")
        assert [s["id"] for s in listed["sources"]] == ["gateway"]
        assert "could not be checked" in listed["not_checked"] and "could not be checked" in found["not_checked"]
        # The same words for a source that is there, one that is not theirs, and none at all.
        calls = [_tool(client, name) for name in ("app-a__search_orders", "app-b__search_orders", "nowhere__x")]
        assert calls[0]["isError"] is True and calls[0]["structuredContent"]["error"] == "access_unknown"
        assert calls[0] == calls[1] == calls[2]
        asked = [_tool(client, "gateway__search_tools", {"source": source}) for source in ("app-a", "nowhere")]
        assert asked[0] == asked[1] and asked[0]["structuredContent"]["error"] == "access_unknown"
        for word in ("app-a", "app-b", "sso.internal"):
            assert word not in json.dumps([listed, found, calls, asked])
        assert behind.a.requests == behind.b.requests == []
        # The gateway's own tools need no answer, and a failure is not kept.
        assert _tool(client, "gateway__whoami")["isError"] is False
        behind.keycloak.clear()
        assert "app-a" in _sources(client)

    def test_nothing_is_asked_with_no_server_or_for_the_gateways_own(self, client, behind):
        _search(client, "", source="gateway")
        assert behind.asked == []
        behind.register("")
        assert set(_sources(client)) == {"gateway"} and "not_checked" not in _search(client, "orders")
        assert behind.asked == []

    def test_what_is_kept_is_bounded(self, client, behind):
        with patch.object(mcp_gateway, "_ROLES_CACHE_MAX", 1):
            _sources(client)
            _as(client, "bob", "gateway__list_sources")
            assert list(mcp_gateway._roles_kept) == ["bob"]


class TestACall:
    def test_it_is_forwarded_as_the_server_expects_it(self, client, behind):
        token = _token()
        r = client.post("/mcp", headers=_bearer(token), json=_rpc("tools/call", {
            "name": "gateway__call_tool",
            "arguments": {"name": "app-a__search_orders", "arguments": {"customer": "ACME", "limit": 5}},
        }))
        # The server's own result, as it is.
        assert r.json()["result"] == FOUND
        (sent,) = behind.a.sent("tools/call")
        assert sent["params"] == {"name": "search_orders", "arguments": {"customer": "ACME", "limit": 5}}
        headers = sent["headers"]
        assert headers["content-type"] == "application/json"
        assert headers["accept"] == "application/json, text/event-stream"
        assert headers["mcp-protocol-version"] == "2025-11-25"
        # The credential is the exchanged token, for that application.
        presented = headers["authorization"].removeprefix("Bearer ")
        claims = pyjwt.decode(presented, options={"verify_signature": False})
        assert claims["aud"] == "app-a" and claims["azp"] == AUDIENCE and claims["preferred_username"] == "alice"
        assert presented != token
        (exchange,) = behind.exchanges
        assert exchange["audience"] == "app-a" and exchange["subject_token"] == token

    def test_the_persons_own_token_never_reaches_a_server(self, client, behind):
        token = _token()
        for params in (
            {"name": "gateway__list_sources", "arguments": {}},
            {"name": "gateway__search_tools", "arguments": {"query": "orders"}},
            {"name": "gateway__call_tool", "arguments": {"name": "app-a__search_orders", "arguments": {}}},
        ):
            client.post("/mcp", headers=_bearer(token), json=_rpc("tools/call", params))
        assert {r["method"] for r in behind.a.requests} == {"initialize", "tools/list", "tools/call"}
        for request in behind.a.requests:
            assert token not in json.dumps(request)
            assert request["headers"]["authorization"].startswith("Bearer ")
            # Nothing else says who it is: no header of the gateway's, no key.
            assert not {h for h in request["headers"] if h.startswith("x-")}

    def test_no_token_argument_or_result_is_logged_or_answered(self, client, behind):
        token = _token()
        with patch.object(mcp_gateway, "logger") as gateway_log, patch.object(mcp_downstream, "logger") as server_log:
            r = client.post("/mcp", headers=_bearer(token), json=_rpc("tools/call", {
                "name": "gateway__call_tool",
                "arguments": {"name": "app-a__search_orders", "arguments": {"customer": "secret-customer"}},
            }))
        exchanged = behind.a.sent("tools/call")[0]["headers"]["authorization"].removeprefix("Bearer ")
        logged = json.dumps([[str(a) for a in c.args] for c in gateway_log.method_calls + server_log.method_calls])
        assert token not in r.text and exchanged not in r.text
        for kept_out in (token, exchanged, "secret-customer", "SO-1", "internal.test"):
            assert kept_out not in logged
        # One line for the call, under the tool that ran.
        lines = [" ".join(str(a) for a in c.args) for c in gateway_log.info.call_args_list]
        assert len(lines) == 1 and "app-a__search_orders" in lines[0] and "alice" in lines[0]
        assert "gateway__call_tool" not in lines[0] and "True" in lines[0]

    def test_the_servers_own_tool_error_comes_back_as_it_is(self, client, behind):
        behind.a.result = {"content": [{"type": "text", "text": "customer: required"}], "isError": True}
        result = _tool(client, "app-a__search_orders", {})
        assert result == behind.a.result
        # A refusal by the tool is an answer: the server is not counted as failing.
        assert mcp_downstream.status()["app-a"]["failures"] == 0

    def test_the_exchanged_token_is_kept_per_person(self, client, behind):
        for _ in range(3):
            _tool(client, "app-a__search_orders", {"customer": "ACME"})
        assert len(behind.exchanges) == 1
        _as(client, "bob", "app-a__search_orders", {"customer": "ACME"})
        assert len(behind.exchanges) == 2
        tokens = {request["headers"]["authorization"] for request in behind.a.sent("tools/call")}
        users = {pyjwt.decode(t.removeprefix("Bearer "), options={"verify_signature": False})["preferred_username"]
                 for t in tokens}
        assert len(tokens) == 2 and users == {"alice", "bob"}

    def test_a_token_about_to_expire_is_not_kept(self, client, behind):
        behind.keycloak["expires_in"] = mcp_downstream.TOKEN_MARGIN_S
        _tool(client, "app-a__search_orders")
        _tool(client, "app-a__search_orders")
        assert len(behind.exchanges) >= 3   # the catalogue's, then one per call

    def test_a_worker_that_never_searched_can_still_call(self, client, behind):
        # The search ran on another worker: this one fetches the tools first.
        assert _tool(client, "app-a__search_orders", {"customer": "ACME"}) == FOUND
        assert [r["method"] for r in behind.a.requests] == ["initialize", "tools/list", "tools/call"]

    def test_a_tool_the_server_does_not_have(self, client, behind):
        result = _tool(client, "app-a__drop_everything")
        assert result["isError"] is True and result["structuredContent"]["error"] == "unknown_tool"
        assert behind.a.sent("tools/call") == []


class TestWhenAServerDoesNotAnswer:
    def _failed(self, client, behind, answer) -> dict:
        _sources(client)   # the catalogue is there
        behind.a.script = _only("tools/call", answer)
        result = _tool(client, "app-a__search_orders", {"customer": "ACME"})
        assert result["isError"] is True
        return result["structuredContent"]

    def test_a_timeout_is_said_and_the_call_is_never_sent_again(self, client, behind):
        said = self._failed(client, behind, httpx.ReadTimeout("app-a.internal.test did not answer"))
        assert said["error"] == "source_timeout" and said["source"] == "app-a"
        assert "not sent again" in said["message"]
        assert len(behind.a.sent("tools/call")) == 1

    @pytest.mark.parametrize("answer, kind", [
        (httpx.ConnectError("no route to app-a.internal.test"), mcp_downstream.UNREACHABLE),
        (httpx.Response(503, text="upstream app-a.internal.test down"), mcp_downstream.SERVER_ERROR),
        (httpx.Response(404, text="no such path"), mcp_downstream.BAD_STATUS),
        (httpx.Response(302, headers={"location": "https://elsewhere.test/mcp"}), mcp_downstream.BAD_STATUS),
        (httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"}), mcp_downstream.NOT_JSON),
        (httpx.Response(200, text="event: message\ndata: {}\n\n", headers={"content-type": "text/event-stream"}),
         mcp_downstream.EVENT_STREAM),
        (httpx.Response(200, text="{not json", headers={"content-type": "application/json"}), mcp_downstream.NOT_JSON),
        (httpx.Response(200, json={"hello": "world"}), mcp_downstream.BAD_ANSWER),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {}}), mcp_downstream.BAD_ANSWER),
    ])
    def test_it_is_a_tool_error_that_names_the_source_and_nothing_inside_it(self, client, behind, answer, kind):
        with patch.object(mcp_gateway, "logger") as log:
            said = self._failed(client, behind, answer)
        assert said["error"] == "source_unavailable" and said["source"] == "app-a"
        assert "internal.test" not in json.dumps(said) and "elsewhere" not in json.dumps(said)
        assert len(behind.a.sent("tools/call")) == 1     # not sent again, and no redirect followed
        line = " ".join(str(a) for a in log.info.call_args_list[-1].args)
        assert kind in line and "internal.test" not in line
        assert mcp_downstream.status()["app-a"]["call"]["kind"] == kind

    def test_the_other_sources_go_on(self, client, behind):
        self._failed(client, behind, httpx.ConnectError("down"))
        assert _tool(client, "gateway__whoami")["isError"] is False
        assert _search(client, "who am i")["tools"][0]["name"] == "gateway__whoami"

    def test_an_answer_too_large_asks_for_less(self, client, behind):
        big = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "x" * mcp_downstream.MAX_RESPONSE_BYTES}]}}
        said = self._failed(client, behind, httpx.Response(200, json=big))
        assert said["error"] == "result_too_large"
        assert mcp_downstream.status()["app-a"]["failures"] == 0   # about the question, not the server

    def test_a_refused_token_is_exchanged_again_once(self, client, behind):
        _sources(client)
        refused = []

        def script(message, request):
            if message["method"] == "tools/call" and not refused:
                refused.append(request.headers["authorization"])
                return httpx.Response(401)
            return None

        behind.a.script = script
        before = len(behind.exchanges)
        assert _tool(client, "app-a__search_orders") == FOUND
        first, second = [r["headers"]["authorization"] for r in behind.a.sent("tools/call")]
        assert first != second and len(behind.exchanges) == before + 1

    def test_refused_twice_is_an_error_and_no_third_try(self, client, behind):
        said = self._failed(client, behind, httpx.Response(401))
        assert said["error"] == "source_refused_credential"
        assert len(behind.a.sent("tools/call")) == 2
        assert ("alice", "app-a") not in mcp_downstream._tokens   # the refused token is not kept
        assert mcp_downstream.status()["app-a"]["call"]["kind"] == mcp_downstream.UNAUTHORIZED

    def test_a_403_is_the_servers_no(self, client, behind):
        assert self._failed(client, behind, httpx.Response(403))["error"] == "source_refused"
        assert len(behind.a.sent("tools/call")) == 1

    def test_the_servers_protocol_error_is_passed_on_and_its_tools_read_again(self, client, behind):
        def error(message, request):
            if message["method"] != "tools/call":
                return None
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"],
                                             "error": {"code": -32602, "message": "Unknown tool: search_orders"}})

        _sources(client)
        behind.a.script = error
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "tool_refused" and said["said"] == "Unknown tool: search_orders"
        fetched = len(behind.a.sent("tools/list"))
        _search(client, "orders")
        assert len(behind.a.sent("tools/list")) == fetched + 1

    def test_after_failing_repeatedly_it_is_left_alone_for_a_moment(self, client, behind):
        _sources(client)
        behind.a.script = _only("tools/call", httpx.Response(500))
        for _ in range(mcp_downstream.BREAKER_FAILURES):
            _tool(client, "app-a__search_orders")
        sent = len(behind.a.requests)
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "source_unavailable" and len(behind.a.requests) == sent   # not asked
        # A search does not offer it meanwhile, and says a source was left out.
        found = _search(client, "orders")
        assert "app-a" not in {t["source"] for t in found["tools"]} and found["not_loaded"] == ["app-a"]
        assert _sources(client)["app-a"]["note"]
        assert mcp_downstream.status()["app-a"]["paused_s"] > 0

        # The pause over: one request tries, and a good answer ends it.
        mcp_downstream._states["app-a"].paused_until = 0.0
        behind.a.script = None
        assert _tool(client, "app-a__search_orders") == FOUND
        assert mcp_downstream.status()["app-a"]["failures"] == 0 and not mcp_downstream.paused("app-a")

    def test_while_it_is_tried_again_the_others_stay_out(self, behind):
        state = mcp_downstream._state("app-a")
        state.failures = mcp_downstream.BREAKER_FAILURES
        assert mcp_downstream._admit(state) is True      # the one that tries
        assert mcp_downstream._admit(state) is False     # everyone else, until it is known how it went

    def test_a_full_server_is_not_queued_for(self, client, behind):
        _sources(client)
        mcp_downstream._state("app-a").in_flight = mcp_downstream.PER_SERVER_CALLS
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "source_busy" and behind.a.sent("tools/call") == []

    def test_a_slow_server_is_bounded_as_a_whole(self, behind):
        # The limit is on the whole exchange, not on each read.
        async def slow(server, token, payload, timeout_s):
            await asyncio.sleep(5)

        server = mcp_servers.get("app-a")
        with patch.object(mcp_downstream, "_exchange_bytes", slow):
            with pytest.raises(mcp_downstream.Failure) as failed:
                asyncio.run(mcp_downstream._post(server, "t", {"id": 1}, 0.05))
        assert failed.value.kind == mcp_downstream.TIMEOUT


class TestWhenKeycloakDoesNot:
    def test_a_refused_exchange_reaches_no_server(self, client, behind):
        _sources(client)
        mcp_downstream._tokens.clear()
        behind.keycloak["refuse"] = "access_denied"
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "no_credential" and behind.a.sent("tools/call") == []
        # Not the server's fault, and not remembered: the next call asks again.
        assert mcp_downstream.status()["app-a"]["failures"] == 0
        behind.keycloak.clear()
        assert _tool(client, "app-a__search_orders") == FOUND

    def test_keycloak_not_reached(self, client, behind):
        _sources(client)
        mcp_downstream._tokens.clear()
        behind.keycloak["raise"] = httpx.ConnectError("sso.internal.test")
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "credential_unavailable" and "sso.internal" not in json.dumps(said)

    def test_a_kept_token_is_used_while_keycloak_is_down(self, client, behind):
        _tool(client, "app-a__search_orders")
        behind.keycloak["raise"] = httpx.ConnectError("down")
        assert _tool(client, "app-a__search_orders") == FOUND

    def test_a_search_without_a_credential_says_what_was_left_out(self, client, behind):
        behind.keycloak["refuse_exchange"] = "access_denied"
        found = _search(client, "orders")
        assert found["not_loaded"] == ["app-a"] and "could not be reached" in found["hint"]
        assert behind.a.requests == []
        # About this person, not the server: the next search tries at once.
        behind.keycloak.clear()
        assert "not_loaded" not in _search(client, "orders")


class TestTheCatalogue:
    def test_it_is_fetched_once_and_shared(self, client, behind):
        for _ in range(3):
            _search(client, "orders")
        _as(client, "bob", "gateway__search_tools", {"query": "orders"})
        assert len(behind.a.sent("initialize")) == 1 and len(behind.a.sent("tools/list")) == 1
        # bob's search asked Keycloak for nothing: the tools were known.
        assert len(behind.exchanges) == 1

    def test_it_is_fetched_again_when_its_time_is_up(self, client, behind):
        _search(client, "orders")
        behind.a.tools = [ORDERS, SHIP, {"name": "get_warranty", "description": "Warranty terms of a product"}]
        assert _search(client, "warranty")["matches"] == 0
        mcp_downstream.expire(mcp_servers.get("app-a"))
        assert _search(client, "warranty")["tools"][0]["name"] == "app-a__get_warranty"
        assert len(behind.a.sent("tools/list")) == 2

    def test_one_that_cannot_be_refreshed_stays_in_use(self, client, behind):
        _search(client, "orders")
        mcp_downstream.expire(mcp_servers.get("app-a"))
        behind.a.script = _only("initialize", httpx.Response(502))
        found = _search(client, "orders")
        assert found["tools"][0]["name"] == "app-a__search_orders" and "not_loaded" not in found
        assert mcp_downstream.status()["app-a"]["fetch"]["kind"] == mcp_downstream.SERVER_ERROR

    def test_a_server_that_cannot_be_read_is_left_out_and_not_asked_at_once(self, client, behind):
        behind.a.script = lambda message, request: httpx.ConnectError("down")
        found = _search(client, "orders")
        assert found["not_loaded"] == ["app-a"] and "app-a" not in {t["source"] for t in found["tools"]}
        assert _sources(client)["app-a"]["tools"] == 0 and _sources(client)["app-a"]["note"]
        asked = len(behind.a.requests)
        _search(client, "orders")
        assert len(behind.a.requests) == asked      # not again within the retry time
        # A call says the source is not available, not that the tool is unknown.
        said = _tool(client, "app-a__search_orders")["structuredContent"]
        assert said["error"] == "source_unavailable"
        mcp_downstream._states["app-a"].retry_fetch_at = 0.0
        behind.a.script = None
        assert "not_loaded" not in _search(client, "orders")

    def test_every_page_is_read_up_to_a_bound(self, client, behind):
        def pages(message, request):
            if message["method"] != "tools/list":
                return None
            cursor = (message.get("params") or {}).get("cursor", "0")
            n = int(cursor)
            return _answer(message, {"tools": [{"name": f"tool_{n}", "description": f"page {n}"}], "nextCursor": str(n + 1)})

        behind.a.script = pages
        assert _sources(client)["app-a"]["tools"] == mcp_downstream.MAX_PAGES
        assert len(behind.a.sent("tools/list")) == mcp_downstream.MAX_PAGES

    def test_what_a_server_lists_is_checked_before_it_is_kept(self, client, behind):
        behind.a.tools = [
            ORDERS,
            {"name": "bad name\ninjected", "description": "x"},
            {"name": "x" * 101}, {"description": "no name"}, "not a tool",
            dict(ORDERS),                                           # the same name twice
            {"name": "huge", "inputSchema": {"description": "x" * 30_000}},
            {"name": "plain", "description": "d" * 5000, "inputSchema": "nope"},
        ]
        behind.a.instructions = "第一行。\n\n" + "很長的說明 " * 200
        source = _sources(client)["app-a"]
        assert source["tools"] == 2 and len(source["description"]) <= 300 and "\n" not in source["description"]
        assert mcp_downstream.status()["app-a"]["dropped"] == 6
        (plain,) = [t for t in _search(client, "plain", source="app-a")["tools"] if t["name"] == "app-a__plain"]
        assert plain["inputSchema"] == {"type": "object"} and len(plain["description"]) <= 2000
        assert "injected" not in json.dumps(_search(client, "bad name injected", source="app-a"))

    def test_a_server_without_a_title_goes_by_its_name_or_its_id(self, client, behind):
        behind.a.info, behind.a.instructions = {"name": "orders-mcp"}, ""
        source = _sources(client)["app-a"]
        assert source["title"] == "orders-mcp" and source["description"] == ""

    def test_a_changed_address_is_a_server_not_read_yet(self, client, behind):
        _search(client, "orders")
        behind.register(REGISTRY.replace("https://app-a.internal.test/mcp", "https://app-b.internal.test/mcp"))
        assert mcp_downstream.catalog(mcp_servers.get("app-a")) is None
        assert _sources(client)["app-a"]["title"] == "App B"      # read from where it is now

    def test_a_search_does_not_wait_for_a_slow_server(self, client, behind):
        async def never(server, person, gate):
            await asyncio.sleep(30)

        with patch.object(mcp_downstream, "_fetch_and_keep", never), patch.object(mcp_downstream, "LOAD_BUDGET_S", 0.05):
            started = time.monotonic()
            found = _search(client, "who am i")
        assert time.monotonic() - started < 5
        assert found["not_loaded"] == ["app-a"] and found["tools"][0]["name"] == "gateway__whoami"

    def test_fetching_reads_and_calls_no_tool(self, client, behind):
        _sources(client)
        _search(client, "orders")
        assert {r["method"] for r in behind.a.requests} == {"initialize", "tools/list"}


class TestBounds:
    def test_an_exchange_is_not_waited_for_forever(self, mcp_env):  # noqa: F811
        def slow(subject_token, audience):
            time.sleep(0.4)
            return {"ok": True, "access_token": "t", "expires_in": 300}

        async def go():
            with patch.object(mcp_gateway, "exchange", slow), patch.object(mcp_gateway, "_EXCHANGE_WAIT_S", 0.05):
                result = await mcp_gateway.exchange_async("token", "app-a")
                await asyncio.sleep(0.5)     # the call itself ends by its own timeout
                return result

        assert asyncio.run(go())["error"] == mcp_gateway.TIMED_OUT
        assert mcp_gateway._exchange_pending == 0

    def test_past_the_queue_an_exchange_is_refused_at_once(self, mcp_env):  # noqa: F811
        async def go():
            with patch.object(mcp_gateway, "_exchange_pending", mcp_gateway._EXCHANGE_PENDING_MAX), \
                    patch.object(mcp_gateway, "exchange", side_effect=AssertionError("asked")):
                return await mcp_gateway.exchange_async("token", "app-a")

        assert asyncio.run(go())["error"] == mcp_gateway.BUSY

    def test_the_kept_tokens_are_bounded(self, behind):
        async def exchange(token, audience):
            return {"ok": True, "access_token": f"t-{audience}", "expires_in": 300}

        async def go():
            for n in range(mcp_downstream.TOKEN_CACHE_MAX + 50):
                await mcp_downstream.token_for(mcp_downstream.Person(f"user-{n}", "t1", exchange), "app-a")

        with patch.object(mcp_downstream, "TOKEN_CACHE_MAX", 100):
            asyncio.run(go())
            assert len(mcp_downstream._tokens) <= 100

    def test_the_person_is_not_shown_with_their_token(self):
        person = mcp_downstream.Person("alice", "the-token", lambda token, audience: None)
        assert "the-token" not in repr(person)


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

    def test_it_knows_no_request_no_account_no_billing_and_not_the_gateways_own_module(self):
        names = self._imports("app/services/mcp_downstream.py")
        assert not {n for n in names if n.split(".")[0] in ("fastapi", "starlette", "sqlmodel")}
        for kept_out in ("app.routers", "app.core.deps", "app.core.database", "app.services.billing",
                         "app.services.mcp_gateway", "app.core.server_state", "app.models"):
            assert not {n for n in names if n.startswith(kept_out)}, kept_out

    def test_the_servers_have_a_client_of_their_own_that_follows_no_redirect(self):
        from app.core import server_state

        mcp_downstream.reset()
        with patch.dict("os.environ", {"MCP_CA_FILE": "", "KEYCLOAK_CA_FILE": ""}):
            own = mcp_downstream._http()
        try:
            assert own is mcp_downstream._http() and own.follow_redirects is False
            assert "mcp_downstream" not in (self.ROOT / "app/core/server_state.py").read_text(encoding="utf-8")
            assert own is not getattr(server_state, "_client", None)
        finally:
            asyncio.run(mcp_downstream.aclose())
        assert mcp_downstream._client is None

    def test_an_address_comes_from_the_registry_and_from_nowhere_else(self):
        # No tool takes an address, and nothing a client sent is a URL to call.
        source = (self.ROOT / "app/services/mcp_downstream.py").read_text(encoding="utf-8")
        assert source.count("server.url") >= 1 and source.count('.stream("POST", server.url') == 1
        # The one other request: an admin's test of the address, which carries no token.
        assert source.count(".stream(") == 2 and source.count('.stream("GET", server.url') == 1
        reach = source.split("async def reach")[1].split("\n\n\n")[0]
        assert "Authorization" not in reach and "token" not in reach.split('"""')[2]
        assert ".get(" not in source.split("async def _exchange_bytes")[1].split("async def _send")[0].replace("headers.get(", "")
