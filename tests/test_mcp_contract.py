"""The admin's *Check contract* (app/services/mcp_contract.py): whether a
registered MCP server is built as docs/mcp-gateway/downstream.md asks."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import jwt as pyjwt
import pytest
from sqlmodel import select

from app.models.schema import AuditLog
from app.services import mcp_contract, mcp_downstream
from tests.conftest import web_auth_header
from tests.test_mcp_admin import JSON, _signed_in
from tests.test_mcp_downstream import ORDERS, REGISTRY, SHIP, _answer, behind  # noqa: F401  (behind: a fixture)
from tests.test_mcp_gateway import _REALM_KEY, mcp_env  # noqa: F401  (mcp_env: a fixture)

ROOT = Path(__file__).resolve().parents[1]
GOOD = [
    {**ORDERS, "inputSchema": {"type": "object", "properties": {"customer": {"type": "string", "description": "名稱"}}}},
    {**SHIP, "inputSchema": {"type": "object", "properties": {"order": {"type": "string", "description": "SO-1"}}}},
]


def _verifies(message, request):
    """A server that checks the token as the contract asks."""
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    try:
        pyjwt.decode(token, _REALM_KEY.public_key(), algorithms=["RS256"], audience="app-a")
    except pyjwt.PyJWTError:
        return httpx.Response(401)
    return None


def _then(script):
    return lambda message, request: _verifies(message, request) or script(message, request)


@pytest.fixture
def good(behind):  # noqa: F811
    behind.a.tools = list(GOOD)
    behind.a.script = _verifies
    return behind


def _check(client, headers, server_id="app-a"):
    r = client.post(f"/admin/mcp-servers/{server_id}/contract", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _said(result, point, state):
    return " ".join(s["text"] for s in result["steps"] if s["point"] == point and s["state"] == state)


class TestAServerThatKeepsToIt:
    def test_every_point_a_read_can_show_is_ok(self, client, admin_user, good, monkeypatch):
        result = _check(client, _signed_in(monkeypatch))
        assert result["ok"] and result["complete"]
        assert {s["state"] for s in result["steps"]} == {"ok"}, result["steps"]
        assert {s["point"] for s in result["steps"]} == {1, 2, 4, 5, 7, 8, 11, 14}
        assert [s["point"] for s in result["steps"]] == sorted(s["point"] for s in result["steps"])

    def test_every_point_is_checked_or_asked_of_the_team(self):
        # And the numbers are the document's.
        doc = (ROOT / "docs/mcp-gateway/downstream.md").read_text(encoding="utf-8")
        table = doc[doc.index("## 要求"):doc.index("## gateway 會對下游送什麼")]
        assert {int(n) for n in re.findall(r"^\| (\d+) \|", table, re.M)} == set(mcp_contract.POINTS)
        manual = {point for point, _ in mcp_contract.MANUAL}
        assert manual | {1, 2, 4, 5, 7, 8, 11, 14} == set(mcp_contract.POINTS)

    def test_only_reads_and_never_the_admins_own_token(self, client, admin_user, good, monkeypatch, db_session):
        headers = _signed_in(monkeypatch)
        result = _check(client, headers)
        own = headers["Authorization"].removeprefix("Bearer ")
        assert [r["method"] for r in good.a.requests] == ["tools/list", "tools/list", "tools/list", "initialize", "tools/list"]
        assert "authorization" not in good.a.requests[0]["headers"]
        sent = [r["headers"]["authorization"].removeprefix("Bearer ") for r in good.a.requests[1:]]
        assert own not in sent
        spoilt, real = sent[0], sent[1]
        assert spoilt != real and spoilt.rsplit(".", 1)[0] == real.rsplit(".", 1)[0] and set(sent[1:]) == {real}
        row = db_session.exec(select(AuditLog)).all()[-1]
        for text in (json.dumps(result), row.detail):
            assert own not in text and real not in text and "internal.test" not in text
        assert mcp_downstream.status() == {}      # nothing remembered

    def test_ask_refuses_anything_that_is_not_a_read(self):
        with pytest.raises(ValueError):
            asyncio.run(mcp_downstream.ask(None, "", "tools/call"))


class TestWhatBreaksIt:
    def test_taking_anyone(self, client, admin_user, good, monkeypatch):
        good.a.script = None
        result = _check(client, _signed_in(monkeypatch))
        said = _said(result, 2, "fail")
        assert not result["ok"] and "without a token" in said and "wrong signature" in said

    def test_not_checking_the_signature(self, client, admin_user, good, monkeypatch):
        good.a.script = lambda m, r: None if r.headers.get("authorization") else httpx.Response(401)
        result = _check(client, _signed_in(monkeypatch))
        assert "wrong signature" in _said(result, 2, "fail") and "without a token" in _said(result, 2, "ok")

    def test_refusing_with_another_status(self, client, admin_user, good, monkeypatch):
        good.a.script = lambda m, r: httpx.Response(403) if _verifies(m, r) else None
        result = _check(client, _signed_in(monkeypatch))
        assert result["ok"] and "HTTP 403 and not 401" in _said(result, 2, "warn")

    def test_refusing_the_exchanged_token(self, client, admin_user, good, monkeypatch):
        good.a.script = lambda m, r: httpx.Response(401)
        result = _check(client, _signed_in(monkeypatch))
        assert "must not require azp" in str(result["steps"]) and not result["ok"] and not result["complete"]

    def test_an_event_stream(self, client, admin_user, good, monkeypatch):
        good.a.script = _then(lambda m, r: httpx.Response(200, headers={"content-type": "text/event-stream"}, text="data: {}\n\n"))
        assert "event stream" in _said(_check(client, _signed_in(monkeypatch)), 11, "fail")

    def test_wanting_an_initialize_first(self, client, admin_user, good, monkeypatch):
        seen = []

        def script(m, r):
            seen.append(m["method"])
            return httpx.Response(400) if m["method"] == "tools/list" and "initialize" not in seen else None
        good.a.script = _then(script)
        result = _check(client, _signed_in(monkeypatch))
        assert "no initialize came before" in _said(result, 4, "fail") and result["complete"]

    @pytest.mark.parametrize("wants_it,state", [(True, "fail"), (False, "warn")])
    def test_a_session(self, client, admin_user, good, monkeypatch, wants_it, state):
        def script(m, r):
            if m["method"] == "initialize":
                answer = _answer(m, {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": good.a.info})
                answer.headers["Mcp-Session-Id"] = "s-1"
                return answer
            return httpx.Response(400) if wants_it else None
        good.a.script = _then(script)
        assert "session" in _said(_check(client, _signed_in(monkeypatch)), 4, state)

    def test_the_tools(self, client, admin_user, good, monkeypatch):
        good.a.tools = [{"name": "bad name", "description": "x"}, {"name": "bare"}, SHIP, SHIP]
        good.a.instructions = ""
        result = _check(client, _signed_in(monkeypatch))
        assert "bad name" in _said(result, 14, "fail") and "more than once: create_shipment" in _said(result, 14, "fail")
        assert "bare" in _said(result, 7, "fail")
        assert "No Chinese" in _said(result, 7, "warn") and "no instructions" in _said(result, 7, "warn")
        assert "bare" in _said(result, 9, "warn") and "create_shipment" in _said(result, 9, "warn")

    def test_a_list_that_changes(self, client, admin_user, good, monkeypatch):
        lists = iter([GOOD[:1], GOOD])
        good.a.script = _then(lambda m, r: _answer(m, {"tools": next(lists)}) if m["method"] == "tools/list" else None)
        assert "other tools" in _said(_check(client, _signed_in(monkeypatch)), 5, "fail")

    def test_slow(self, client, admin_user, good, monkeypatch):
        monkeypatch.setattr(mcp_contract, "SLOW_S", -1)
        assert "slowest" in _said(_check(client, _signed_in(monkeypatch)), 8, "warn")

    @pytest.mark.parametrize("error,point", [(httpx.ConnectError("secret-host"), 1), (httpx.ReadTimeout("secret-host"), 8)])
    def test_no_answer_ends_it(self, client, admin_user, good, monkeypatch, error, point):
        good.a.script = lambda m, r: error
        result = _check(client, _signed_in(monkeypatch))
        assert _said(result, point, "fail") and "secret-host" not in str(result)
        assert len(good.a.requests) == 1 and good.exchanges == []

    @pytest.mark.parametrize("answer", [{"tools": "x"}, {"tools": [None, 3, {"name": 4}]}, {"tools": [{"name": "a", "inputSchema": []}]}])
    def test_an_answer_that_makes_no_sense_is_said(self, client, admin_user, good, monkeypatch, answer):
        good.a.script = _then(lambda m, r: _answer(m, answer) if m["method"] == "tools/list" else None)
        assert not _check(client, _signed_in(monkeypatch))["ok"]


class TestWhoAsks:
    def test_without_a_role_only_the_refusal_is_asked(self, client, admin_user, good, monkeypatch):
        result = _check(client, _signed_in(monkeypatch), "app-b")
        assert not result["complete"] and result["access"][0]["state"] == "skip"
        assert len(good.b.requests) == 1 and "authorization" not in good.b.requests[0]["headers"]
        assert good.exchanges == []

    def test_one_that_is_switched_off_is_checked(self, client, admin_user, good, monkeypatch):
        good.register(REGISTRY.replace('audience = "app-a"', 'audience = "app-a"\nenabled = false'))
        assert _check(client, _signed_in(monkeypatch))["complete"]

    def test_admins_only_and_registered_only(self, client, admin_user, test_user, good, monkeypatch):
        mine = {**web_auth_header(sub="testuser"), **JSON}
        assert client.post("/admin/mcp-servers/app-a/contract", headers=mine).status_code == 403
        assert good.a.requests == []
        assert client.post("/admin/mcp-servers/nope/contract", headers=_signed_in(monkeypatch)).status_code == 404
