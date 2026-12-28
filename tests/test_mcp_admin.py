"""The admin's *MCP servers* card (Settings tab): the registry of the MCP
servers behind the MCP gateway edited from the page, and one server's
*Test connection*."""

from __future__ import annotations

import ast
import re
import threading
from pathlib import Path

import httpx
from unittest.mock import patch
import pytest
from sqlmodel import select

from app.core import keycloak
from app.models.schema import AuditLog, User
from app.services import mcp_downstream, mcp_preflight, mcp_servers
from tests.conftest import web_auth_header
from tests.test_mcp_downstream import behind  # noqa: F401  (a fixture)
from tests.test_mcp_gateway import AUDIENCE, _token, mcp_env  # noqa: F401  (mcp_env: a fixture)

ROOT = Path(__file__).resolve().parents[1]
JSON = {"Accept": "application/json"}
ENTRY = {"id": "orders", "url": "https://orders.internal.test/mcp", "audience": "orders-app"}


def _admin() -> dict:
    return {**web_auth_header(sub="admin", scopes=["admin"]), **JSON}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "mcp_servers.toml"
    monkeypatch.setattr(mcp_servers, "SERVERS_PATH", path)
    mcp_servers.reset_cache()
    yield path
    mcp_servers.reset_cache()


def _add(client, **over):
    return client.post("/admin/mcp-servers", headers=_admin(), data={"mode": "add", "enabled": "off", **ENTRY, **over})


class TestTheCard:
    def test_it_is_on_the_mcp_gateways_panel_and_empty_without_a_file(self, client, admin_user, registry):
        # The admin has two panels, the LLM gateway's and the MCP gateway's (the
        # owner's decision): the card is on the second, and nothing of it on /admin.
        admin = client.get("/admin", headers=_admin()).text
        assert 'id="mcp-servers"' not in admin and "mcpServerModal" not in admin and "/admin/mcp-servers" not in admin
        body = client.get("/admin/mcp", headers=_admin()).text
        card = body[body.index('id="mcp-servers"'):]
        assert 'id="mcp-servers-empty"' in card and "No file yet" in card
        assert 'data-mcp-open="add"' in card and "/admin/guide#mcp-servers" in card
        # The MCP gateway is off in the tests: the card says so, and still lets one be registered ahead.
        assert 'id="mcp-servers-off"' in card and "MCP_GATEWAY_ENABLED is not on" in card
        assert 'id="mcp-servers-keycloak"' in card and "Standard Token Exchange" in card

    def test_the_card_alone_is_the_card_in_the_page(self, client, admin_user, registry):
        _add(client, title="Orders", roles="viewer, editor", timeout_s="20")
        alone = client.get("/admin/mcp-servers/card", headers=_admin())
        assert alone.status_code == 200 and "<html" not in alone.text
        page = client.get("/admin/mcp", headers=_admin()).text
        assert alone.text.strip() in page
        for shown in ('data-mcp-server="orders"', "https://orders.internal.test/mcp", "orders-app",
                      "roles viewer, editor", "20 s a call", 'data-mcp-test="orders"', ">Off</span>",
                      'action="/admin/mcp-servers/orders/enabled"', 'action="/admin/mcp-servers/orders/delete"'):
            assert shown in alone.text, shown
        assert 'id="mcp-servers-empty"' not in alone.text

    def test_what_an_admin_wrote_is_escaped(self, client, admin_user, registry):
        _add(client, title="<script>alert(1)</script>", description='"><img src=x onerror=alert(1)>')
        body = client.get("/admin/mcp-servers/card", headers=_admin()).text
        assert "<script>alert(1)</script>" not in body and "<img src=x" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
        # Also where the Edit button carries the entry to the window: an attribute's value, quotes escaped.
        assert 'data-title="&lt;script&gt;alert(1)&lt;/script&gt;"' in body
        assert 'data-description="&#34;&gt;&lt;img src=x onerror=alert(1)&gt;"' in body

    def test_the_form_is_a_window_that_opens_on_the_button(self, client, admin_user, registry):
        # The owner's wish: the card is the list, and the form pops out when
        # "Add server" (or a row's Edit) is pressed. One form for both, in
        # the page, hidden until then; the card alone holds no field of it.
        _add(client, title="Orders", keywords="訂單, shipping", roles="viewer", timeout_s="20")
        card = client.get("/admin/mcp-servers/card", headers=_admin()).text
        assert 'id="mcp-server-add"' in card and 'data-mcp-open="add"' in card
        assert 'name="url"' not in card and 'name="audience"' not in card and "gw-addform" not in card
        edit = card[card.index('data-mcp-open="edit"'):]
        edit = edit[:edit.index(">")]
        for carried in ('data-id="orders"', 'data-url="https://orders.internal.test/mcp"', 'data-audience="orders-app"',
                        'data-title="Orders"', 'data-keywords="訂單, shipping"', 'data-roles="viewer"', 'data-timeout="20"'):
            assert carried in edit, carried

        page = client.get("/admin/mcp", headers=_admin()).text
        assert page.count('id="mcpServerModal"') == 1
        window = page[page.index('id="mcpServerModal"'):]
        window = window[:window.index("</form>")]
        assert window.startswith('id="mcpServerModal" class="fixed inset-0 hidden"')      # closed until asked for
        assert 'action="/admin/mcp-servers"' in window and 'data-mcp-form="add"' in window
        for field in ("id", "url", "audience", "title", "description", "keywords", "roles", "timeout_s", "owners", "enabled", "mode"):
            assert f'name="{field}"' in window, field
        # What must be filled comes first; the rest is folded and says it is optional.
        more = window.index('id="mcpServerMore"')
        assert window.index('name="audience"') < more < window.index('name="title"')
        assert "all optional" in window
        # Added switched off unless the admin says otherwise.
        assert '<option value="off" selected>' in window

    def test_every_field_says_what_it_is_for(self, client, admin_user, registry):
        page = client.get("/admin/mcp", headers=_admin()).text
        window = page[page.index('id="mcpServerModal"'):]
        window = window[:window.index("</form>")]
        for said in ("A short name you choose for this server", "it cannot be changed later",
                     "The client the application itself has in Keycloak", "The name a model reads for this source",
                     "More words the tool search finds this source by",
                     "Only people who hold one of these roles", "Empty: any role of that client is enough", "Usernames of the people who look after this server"):
            assert said in window, said

    def test_a_file_that_is_not_in_force_is_said(self, client, admin_user, registry):
        registry.write_text("[servers.orders]\nurl = 1\n", encoding="utf-8")
        body = client.get("/admin/mcp-servers/card", headers=_admin()).text
        assert 'id="mcp-servers-error"' in body and "does not overwrite a file that does not validate" in body

    def test_drawing_it_asks_no_server_and_no_keycloak(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        headers = _signed_in(monkeypatch)
        card = client.get("/admin/mcp-servers/card", headers=headers)
        assert card.status_code == 200 and 'data-mcp-server="app-a"' in card.text
        assert 'id="mcp-servers-off"' not in card.text       # the MCP gateway is served here
        assert client.get("/admin", headers=headers).status_code == 200
        for server in behind.servers.values():
            assert server.requests == [] and server.gets == []
        assert behind.exchanges == []

    def test_admins_only(self, client, test_user, registry):
        mine = {**web_auth_header(sub="testuser"), **JSON}
        assert client.get("/admin/mcp-servers/card", headers=mine).status_code == 403
        for path, data in (
            ("/admin/mcp-servers", {"mode": "add", "enabled": "on", **ENTRY}),
            ("/admin/mcp-servers/orders/enabled", {"enabled": "on"}),
            ("/admin/mcp-servers/orders/delete", {}),
            ("/admin/mcp-servers/orders/test", {}),
        ):
            assert client.post(path, headers=mine, data=data).status_code == 403, path
        assert not registry.exists()


class TestThePanel:
    """GET /admin/mcp: the MCP gateway's panel, a page of its own."""

    def test_admins_only(self, client, test_user):
        assert client.get("/admin/mcp", headers=web_auth_header(sub="testuser", scopes=["read"])).status_code == 403

    def test_its_lights_cards_and_servers(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        body = client.get("/admin/mcp", headers=_signed_in(monkeypatch)).text
        main = body[body.index('class="gw-shell-main"'):]
        order = [main.index(marker) for marker in ('id="mcp-status"', 'id="mcp-sign-in"', 'id="status-mcp"', 'id="mcp-servers"')]
        assert order == sorted(order)
        # A light per row, the gateway's own connection first, then the registry and each server.
        lights = re.findall(r'data-light="([^"]+)"', main)
        assert lights[:2] == ["mcp", "mcp-registry"] and "mcp:app-a" in lights
        assert "/admin/guide#mcp-data-sources" in main

    def test_opening_it_asks_no_server_and_no_keycloak(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        headers = _signed_in(monkeypatch)
        assert client.get("/admin/mcp", headers=headers).status_code == 200     # the realm's keys are known now
        with patch.object(keycloak, "_fetch_jwks", side_effect=AssertionError("Keycloak was asked")):
            assert client.get("/admin/mcp", headers=headers).status_code == 200
            assert client.get("/admin", headers=headers).status_code == 200
        assert behind.a.requests == [] and behind.a.gets == [] and behind.exchanges == []

    def test_a_status_that_cannot_be_read_leaves_the_editor(self, client, admin_user, registry):
        _add(client)
        with patch("app.services.system_status.build", side_effect=RuntimeError("boom")):
            body = client.get("/admin/mcp", headers=_admin()).text
        assert 'data-mcp-server="orders"' in body and 'id="mcpServerModal"' in body

    def test_what_is_to_look_at_is_counted_beside_its_name_on_admin(self, client, admin_user, registry, monkeypatch):
        # Switched on where sign-in is not Keycloak: the MCP gateway cannot work.
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
        admin = client.get("/admin", headers=_admin()).text
        link = admin[admin.index('data-admin-panel="mcp"'):]
        link = link[:link.index("</a>")]
        assert "to look at" in link
        mcp = client.get("/admin/mcp", headers=_admin()).text
        assert 'id="mcp-attention"' in mcp and "The MCP gateway is on but not served" in mcp


class TestChanges:
    def test_adding_writes_the_file(self, client, admin_user, registry):
        r = _add(client, keywords="訂單, shipping\norders", roles="viewer")
        assert r.status_code == 200 and r.json() == {"ok": True, "id": "orders", "enabled": False}
        (server,) = mcp_servers.load()
        assert (server.id, server.url, server.audience, server.enabled) == (
            "orders", "https://orders.internal.test/mcp", "orders-app", False,
        )
        assert server.keywords == ("訂單", "shipping", "orders") and server.roles == ("viewer",)
        assert server.timeout_s == mcp_servers.DEFAULT_TIMEOUT_S
        # A plain form post goes back to the page.
        plain = client.post("/admin/mcp-servers", headers=web_auth_header(sub="admin", scopes=["admin"]),
                            data={"mode": "add", "enabled": "on", **ENTRY, "id": "second"}, follow_redirects=False)
        assert plain.status_code == 303 and len(mcp_servers.load()) == 2

    def test_whether_it_is_on_is_said_never_assumed(self, client, admin_user, registry):
        # A box left unticked is not in a form: "on" must not be what a missing value means.
        for value in ("", "true", "1"):
            r = client.post("/admin/mcp-servers", headers=_admin(), data={"mode": "add", **ENTRY, "enabled": value})
            assert r.status_code == 400 and "on or off" in r.json()["detail"], value
        assert not registry.exists()

    @pytest.mark.parametrize("over, said", [
        ({"id": "Orders"}, "id must be"),
        ({"id": "gateway"}, "the gateway's own"),
        ({"url": "orders.internal.test/mcp"}, "http:// or https://"),
        ({"url": "https://admin:pw@orders.internal.test/mcp"}, "user or a password"),
        ({"audience": " "}, "audience"),
        ({"timeout_s": "soon"}, "timeout_s must be a number"),
        ({"timeout_s": "900"}, "timeout_s"),
        ({"mode": "replace"}, "mode must be"),
    ])
    def test_a_refused_entry_writes_nothing(self, client, admin_user, registry, over, said):
        r = _add(client, **over)
        assert r.status_code == 400 and said in r.json()["detail"], r.text
        assert not registry.exists()

    def test_an_id_is_registered_once(self, client, admin_user, registry):
        assert _add(client).status_code == 200
        again = _add(client, url="https://elsewhere.internal.test/mcp")
        assert again.status_code == 400 and "already registered" in again.json()["detail"]
        assert mcp_servers.load()[0].url == ENTRY["url"]

    def test_an_edit_keeps_the_switch(self, client, admin_user, registry):
        _add(client, title="Old")
        client.post("/admin/mcp-servers/orders/enabled", headers=_admin(), data={"enabled": "on"})
        r = client.post("/admin/mcp-servers", headers=_admin(), data={
            "mode": "edit", **ENTRY, "url": "https://orders2.internal.test/mcp", "timeout_s": "30",
            "enabled": "off",   # not an edit's to say: the switch has its own route
        })
        assert r.status_code == 200 and r.json()["enabled"] is True
        (server,) = mcp_servers.load()
        assert server.enabled and server.url == "https://orders2.internal.test/mcp" and server.timeout_s == 30
        assert server.title == ""
        missing = client.post("/admin/mcp-servers", headers=_admin(), data={"mode": "edit", **ENTRY, "id": "nope"})
        assert missing.status_code == 400 and "no server" in missing.json()["detail"].lower()

    def test_the_switch_takes_a_value_never_a_flip(self, client, admin_user, registry):
        _add(client)
        for value in ("", "toggle"):
            r = client.post("/admin/mcp-servers/orders/enabled", headers=_admin(), data={"enabled": value})
            assert r.status_code == 400
        assert mcp_servers.enabled() == ()
        for value, state in (("on", True), ("on", True), ("off", False)):
            r = client.post("/admin/mcp-servers/orders/enabled", headers=_admin(), data={"enabled": value})
            assert r.json() == {"ok": True, "id": "orders", "enabled": state}
            assert mcp_servers.load()[0].enabled is state
        assert client.post("/admin/mcp-servers/nope/enabled", headers=_admin(), data={"enabled": "on"}).status_code == 400

    def test_removing(self, client, admin_user, registry):
        _add(client)
        _add(client, id="second")
        r = client.post("/admin/mcp-servers/orders/delete", headers=_admin())
        assert r.json() == {"ok": True, "id": "orders", "servers": 1}
        assert [server.id for server in mcp_servers.load()] == ["second"]
        assert client.post("/admin/mcp-servers/orders/delete", headers=_admin()).status_code == 400

    def test_a_hand_edit_gone_wrong_is_not_overwritten(self, client, admin_user, registry):
        broken = '[servers.orders]\nurl = "https://orders.internal.test/mcp"\n'   # no audience yet
        registry.write_text(broken, encoding="utf-8")
        for path, data in (
            ("/admin/mcp-servers", {"mode": "add", "enabled": "off", **ENTRY, "id": "second"}),
            ("/admin/mcp-servers/orders/enabled", {"enabled": "off"}),
            ("/admin/mcp-servers/orders/delete", {}),
        ):
            r = client.post(path, headers=_admin(), data=data)
            assert r.status_code == 400 and "Correct the file by hand" in r.json()["detail"], path
        assert registry.read_text(encoding="utf-8") == broken

    def test_every_change_is_in_the_audit_log(self, client, admin_user, registry, db_session):
        _add(client)
        client.post("/admin/mcp-servers/orders/enabled", headers=_admin(), data={"enabled": "on"})
        client.post("/admin/mcp-servers/orders/delete", headers=_admin())
        rows = [row for row in db_session.exec(select(AuditLog).order_by(AuditLog.id)).all() if "/mcp-servers" in row.path]
        assert [row.route for row in rows] == [
            "/admin/mcp-servers", "/admin/mcp-servers/{server_id}/enabled", "/admin/mcp-servers/{server_id}/delete",
        ]
        assert all(row.actor == "admin" and row.status == 200 for row in rows)
        assert ["added", "switched on", "removed"] == [
            __import__("json").loads(row.detail)["mcp_server_change"] for row in rows
        ]


# ---------------------------------------------------------------------------
# Test connection
# ---------------------------------------------------------------------------

def _signed_in(monkeypatch, **claims) -> dict:
    """An admin signed in to the web UI by Keycloak: the token the proxy
    hands the gateway, checked by the real token check."""
    monkeypatch.setattr("app.core.auth._decode_jwt", keycloak.decode)
    over = {
        "azp": AUDIENCE, "preferred_username": "admin", "sub": "sub-admin",
        "resource_access": {AUDIENCE: {"roles": ["admin"]}, "app-a": {"roles": ["viewer"]}},
        **claims,
    }
    token = _token(**over)
    return {"Authorization": f"Bearer {token}", **JSON}


def _test(client, headers, server_id="app-a", **kwargs):
    r = client.post(f"/admin/mcp-servers/{server_id}/test", headers=headers, **kwargs)
    assert r.status_code == 200, r.text
    return r.json()


def _states(result: dict) -> list[tuple[str, str]]:
    return [(step["step"], step["state"]) for step in result["steps"]]


class TestConnection:
    def test_with_a_role_it_goes_as_far_as_the_tool_list(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        headers = _signed_in(monkeypatch)
        result = _test(client, headers)
        assert result["ok"] is True and result["proved"] == "tools"
        assert _states(result) == [("address", "ok"), ("role", "ok"), ("exchange", "ok"), ("tools", "ok")]
        assert result["tools"] == ["search_orders", "create_shipment"]
        assert "2 tools: search_orders, create_shipment. None was called." in result["steps"][3]["text"]
        # The address was asked with nothing of anybody.
        (get,) = behind.a.gets
        assert "authorization" not in get["headers"]
        # One exchange, as the gateway's client, of the admin's own token for the server's audience.
        (exchange,) = behind.exchanges
        assert exchange["audience"] == "app-a" and exchange["client_id"] == AUDIENCE
        assert exchange["subject_token"] == headers["Authorization"].removeprefix("Bearer ")
        # What the server was sent: the exchanged token, never the admin's own; and no tool was called.
        assert [request["method"] for request in behind.a.requests] == ["initialize", "tools/list"]
        for request in behind.a.requests:
            assert request["headers"]["authorization"] != headers["Authorization"]
        assert behind.b.requests == [] and behind.b.gets == []

    def test_what_a_search_would_trip_over_is_said(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.a.tools = [
            {"name": "bare", "inputSchema": {"type": "object"}},        # nothing a search can find it by
            {"name": "not a name", "description": "x"},                 # a name the gateway does not take
        ]
        result = _test(client, _signed_in(monkeypatch))
        assert result["ok"] is True and result["tools"] == ["bare"]
        assert _states(result)[3:] == [("tools", "ok"), ("tools", "warn"), ("tools", "warn")]
        assert "1 tool left out" in result["steps"][4]["text"] and "without a description" in result["steps"][5]["text"]
        behind.a.tools = []
        assert _states(_test(client, _signed_in(monkeypatch)))[-1] == ("tools", "warn")

    def test_no_tool_is_ever_called(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        _test(client, _signed_in(monkeypatch))
        assert behind.a.sent("tools/call") == []
        source = (ROOT / "app/services/mcp_gateway.py").read_text(encoding="utf-8")
        tried = source.split("async def try_source")[1].split("\n_ASCII_WORD")[0]
        assert "mcp_downstream.call(" not in tried and "tools/call" not in tried

    def test_nothing_of_a_token_is_in_the_answer_or_the_log(self, client, admin_user, behind, monkeypatch, db_session):  # noqa: F811
        headers = _signed_in(monkeypatch)
        r = client.post("/admin/mcp-servers/app-a/test", headers=headers)
        mine = headers["Authorization"].removeprefix("Bearer ")
        assert mine not in r.text and "eyJ" not in r.text and "s3cret" not in r.text
        assert "internal.test" not in r.text            # nor the server's address
        row = db_session.exec(select(AuditLog).where(AuditLog.route == "/admin/mcp-servers/{server_id}/test")).one()
        assert "eyJ" not in row.detail and '"mcp_server_test": "tools"' in row.detail

    def test_without_a_role_nothing_is_asked_in_the_admins_name(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        # app-b: the admin holds no role of its client, so the gateway would not offer it to them.
        result = _test(client, _signed_in(monkeypatch), "app-b")
        assert _states(result) == [("address", "ok"), ("role", "skip")]
        assert result["ok"] is True and result["proved"] == "address" and result["tools"] == []
        assert "no role" in result["steps"][1]["text"] and "--source app-b" in result["steps"][1]["fix"]
        assert behind.exchanges == [] and behind.b.requests == []
        assert len(behind.b.gets) == 1

    def test_the_entrys_roles_are_the_rule(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.register('[servers.app-a]\nurl = "https://app-a.internal.test/mcp"\naudience = "app-a"\nroles = ["editor"]\n')
        result = _test(client, _signed_in(monkeypatch))
        assert _states(result)[-1] == ("role", "skip") and "only viewer" in result["steps"][-1]["text"]
        assert behind.exchanges == [] and behind.a.requests == []

    def test_a_server_that_is_switched_off_is_tested_all_the_same(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.register('[servers.app-a]\nurl = "https://app-a.internal.test/mcp"\naudience = "app-a"\nenabled = false\n')
        result = _test(client, _signed_in(monkeypatch))
        assert result["proved"] == "tools" and len(behind.a.sent("tools/list")) == 1

    def test_an_exchange_keycloak_refuses(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.keycloak["refuse_exchange"] = "invalid_client"
        result = _test(client, _signed_in(monkeypatch))
        assert result["ok"] is False and result["proved"] == "address"
        assert _states(result) == [("address", "ok"), ("role", "ok"), ("exchange", "fail")]
        assert "invalid_client" in result["steps"][2]["text"] and "KEYCLOAK_CLIENT_SECRET" in result["steps"][2]["fix"]
        assert behind.a.requests == []      # no token: the server is asked nothing

    def test_keycloak_not_reached(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.keycloak["raise_exchange"] = httpx.ConnectError("no route to sso.example.test")
        result = _test(client, _signed_in(monkeypatch))
        assert _states(result)[-1] == ("exchange", "fail")
        assert "unreachable" in result["steps"][-1]["text"] and "sso.example.test" not in str(result)

    def test_roles_keycloak_does_not_say_are_a_fault_and_not_no_role(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.keycloak["raise"] = httpx.ConnectError("no route to sso.example.test")
        result = _test(client, _signed_in(monkeypatch))
        assert _states(result) == [("address", "ok"), ("role", "fail")] and result["ok"] is False
        assert "unreachable" in result["steps"][-1]["text"] and "sso.example.test" not in str(result)
        assert behind.exchanges == [] and behind.a.requests == []

    @pytest.mark.parametrize("answer, said", [
        (httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: {}\n\n"), "event stream"),
        (httpx.Response(401), "refused the exchanged token"),
        (httpx.Response(404), "status other than 200"),
        (httpx.Response(502), "5xx"),
        (httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "error": {"code": -32000, "message": "tenant  missing"}}), "tenant missing"),
    ])
    def test_a_server_that_does_not_list_its_tools(self, client, admin_user, behind, monkeypatch, answer, said):  # noqa: F811
        def script(message, request):
            if answer.status_code == 200 and "json" in answer.headers.get("content-type", ""):
                return httpx.Response(200, json={**answer.json(), "id": message["id"]})
            return answer

        behind.a.script = script
        result = _test(client, _signed_in(monkeypatch))
        assert result["ok"] is False and result["proved"] == "exchange"
        assert _states(result) == [("address", "ok"), ("role", "ok"), ("exchange", "ok"), ("tools", "fail")]
        assert said in result["steps"][3]["text"]

    @pytest.mark.parametrize("answer, state, said, goes_on", [
        (httpx.ConnectError("no route to app-a.internal.test"), "fail", "not reached (ConnectError)", False),
        (httpx.ReadTimeout("slow"), "fail", "did not answer in time", False),
        (httpx.Response(503), "fail", "HTTP 503", False),
        (httpx.Response(401), "ok", "asks for a token (HTTP 401)", True),
        (httpx.Response(200, json={}), "warn", "carried no token (HTTP 200)", True),
    ])
    def test_the_address(self, client, admin_user, behind, monkeypatch, answer, state, said, goes_on):  # noqa: F811
        behind.a.get_answer = answer
        result = _test(client, _signed_in(monkeypatch))
        assert _states(result)[0] == ("address", state) and said in result["steps"][0]["text"]
        assert "app-a.internal.test" not in str(result)
        # An address that does not answer ends the test: nobody's token is exchanged for it.
        assert (len(result["steps"]) > 1) is goes_on and bool(behind.exchanges) is goes_on
        assert result["ok"] is (state != "fail")

    def test_where_the_mcp_gateway_is_not_served_only_the_address_is_asked(self, client, admin_user, registry, monkeypatch):
        registry.write_text('[servers.orders]\nurl = "https://orders.internal.test/mcp"\naudience = "orders-app"\n', encoding="utf-8")
        seen: list[httpx.Request] = []

        def transport(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(405)

        monkeypatch.setattr(mcp_downstream, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
        result = _test(client, _admin(), "orders")
        assert _states(result) == [("address", "ok"), ("role", "skip")]
        assert "MCP_GATEWAY_ENABLED is not on" in result["steps"][1]["text"] and result["proved"] == "address"
        assert [(request.method, "authorization" in request.headers) for request in seen] == [("GET", False)]

    def test_the_address_is_the_registrys_never_the_requests(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        headers = _signed_in(monkeypatch)
        r = client.post("/admin/mcp-servers/app-a/test?url=https://app-b.internal.test/mcp", headers=headers,
                        data={"url": "https://app-b.internal.test/mcp", "audience": "app-b"})
        assert r.status_code == 200 and behind.b.gets == [] and behind.b.requests == []
        assert behind.exchanges[0]["audience"] == "app-a"
        assert client.post("/admin/mcp-servers/nope/test", headers=headers).status_code == 404
        # ... and the handler takes nothing but the id.
        tree = ast.parse((ROOT / "app/routers/admin/mcp_panel.py").read_text(encoding="utf-8"))
        (handler,) = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "test_mcp_server"]
        assert [arg.arg for arg in handler.args.args] == ["server_id", "request", "admin_user"]

    def test_it_changes_nothing_a_worker_remembers(self, client, admin_user, behind, monkeypatch):  # noqa: F811
        behind.a.script = lambda message, request: httpx.Response(500)
        for _ in range(mcp_downstream.BREAKER_FAILURES + 2):
            _test(client, _signed_in(monkeypatch))
        (server,) = [one for one in mcp_servers.load() if one.id == "app-a"]
        # No catalogue kept, no token kept, and failed tests never pause the server for the people using it.
        assert mcp_downstream.catalog(server) is None and mcp_downstream._tokens == {}
        assert not mcp_downstream.paused("app-a") and "app-a" not in mcp_downstream.status()

    def test_the_exchange_is_on_its_own_threads(self):
        source = (ROOT / "app/services/mcp_gateway.py").read_text(encoding="utf-8")
        tried = source.split("async def try_source")[1].split("\n_ASCII_WORD")[0]
        assert "exchange_async(" in tried and "to_thread" not in tried and " exchange(" not in tried


class TestSignInCheck:
    def test_the_setup_runs_on_a_thread_of_its_own_and_says_what_it_found(self, client, admin_user, registry, monkeypatch):
        threads = []

        def checks(s):
            threads.append(threading.current_thread().name)
            return [mcp_preflight.Check("realm", "PKCE", "fail", "off", "Turn it on"),
                    mcp_preflight.Check("settings", "x", "todo", "later")]
        monkeypatch.setattr(mcp_preflight, "check_setup", checks)
        r = client.post("/admin/mcp-check/setup", headers=_admin())
        assert r.json() == {"ok": False, "steps": [
            {"area": "realm", "title": "PKCE", "state": "fail", "text": "off", "fix": "Turn it on"},
            {"area": "settings", "title": "x", "state": "todo", "text": "later"}]}
        assert threads[0].startswith("mcp-check")
        assert client.post("/admin/mcp-check/setup", headers=_admin()).status_code == 200    # free again

    def test_one_run_at_a_time(self, client, admin_user, registry, monkeypatch):
        monkeypatch.setattr(mcp_preflight, "_panel_running", True)
        assert client.post("/admin/mcp-check/setup", headers=_admin()).status_code == 409

    def test_a_token_is_judged_by_the_endpoints_rule_with_the_sites_role_names(self, client, admin_user, mcp_env):  # noqa: F811
        mcp_env.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        for role, ok in (("user-parent", True), ("read", False)):
            pasted = _token(resource_access={AUDIENCE: {"roles": [role]}})
            r = client.post("/admin/mcp-check/token", headers=_admin(), data={"token": pasted}).json()
            assert r["ok"] is ok, r
        assert "user-parent" in str([s for s in r["steps"] if s["state"] == "fail"])

    def test_what_is_pasted_is_kept_nowhere(self, client, admin_user, mcp_env, db_session):  # noqa: F811
        pasted = _token(preferred_username="newcomer")
        with patch("app.services.audit._write") as audited:
            r = client.post("/admin/mcp-check/token", headers=_admin(), data={"token": pasted})
        assert r.status_code == 200 and pasted not in r.text and not audited.called
        assert db_session.exec(select(User).where(User.username == "newcomer")).first() is None

    @pytest.mark.parametrize("pasted", ["", "   ", "x" * 50_001])
    def test_what_cannot_be_one_is_a_400(self, client, admin_user, mcp_env, pasted):  # noqa: F811
        assert client.post("/admin/mcp-check/token", headers=_admin(), data={"token": pasted}).status_code == 400

    def test_admins_only(self, client, test_user):
        for path in ("setup", "token"):
            assert client.post(f"/admin/mcp-check/{path}", headers=web_auth_header(sub="testuser"),
                               data={"token": "x"}).status_code == 403


class TestWiring:
    def test_the_service_names_no_preflight_and_the_router_tests_through_the_service(self):
        router = (ROOT / "app/routers/admin/mcp_panel.py").read_text(encoding="utf-8")
        assert "mcp_gateway.try_source(" in router and "mcp_downstream" not in router
        # Of the preflight the panel runs what takes nobody's token anywhere: check_source and
        # run() send one on, and close the HTTP client the gateway shares.
        assert set(re.findall(r"mcp_preflight\.(\w+)", router)) == {"FAIL", "Busy", "setup_for_panel", "check_token"}
        service = (ROOT / "app/services/mcp_gateway.py").read_text(encoding="utf-8")
        assert "mcp_preflight" not in service and "mcp_contract" not in service
        # The token of whoever pressed the button, by the endpoint's own check.
        assert "mcp_view.signed_in_caller" in router and "decode_for" not in router
        assert "keycloak.decode_for(" in (ROOT / "app/services/mcp_view.py").read_text(encoding="utf-8")

    def test_the_card_is_a_section_with_a_guide_entry(self):
        from app.services import admin_guide, admin_nav

        assert ("mcp", "mcp-servers") in {(section.tab, section.id) for section in admin_nav.MCP_SECTIONS}
        assert "mcp-servers" not in {section.id for section in admin_nav.SECTIONS}
        assert "mcp-servers" in admin_guide.entry_ids()

    def test_the_hint_for_a_refused_exchange_is_one_reading(self):
        # The page's test and the preflight read Keycloak's refusal the same way.
        preflight = (ROOT / "app/services/mcp_preflight.py").read_text(encoding="utf-8")
        assert "def _refusal_hint" not in preflight and preflight.count("mcp_gateway.exchange_hint(") >= 3
