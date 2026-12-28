"""The dashboard's *MCP* section (app/services/mcp_view.py,
app/routers/dashboard/mcp.py): who is shown what, and the two checks a
person runs of a server an admin assigned to them (the registry's owners)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlmodel import select

from app.models.schema import AuditLog, User
from app.services import mcp_gateway, mcp_preflight, mcp_servers, mcp_view
from tests.conftest import web_auth_header
from tests.test_mcp_admin import JSON, _add, _admin, _signed_in, registry  # noqa: F401  (registry: a fixture)
from tests.test_mcp_downstream import REGISTRY, behind  # noqa: F401  (behind: a fixture)
from tests.test_mcp_gateway import AUDIENCE, mcp_env  # noqa: F401  (mcp_env: a fixture)

ROOT = Path(__file__).resolve().parents[1]
MINE = REGISTRY.replace('audience = "app-a"', 'audience = "app-a"\nowners = ["testuser"]')


def _me(monkeypatch, **roles) -> dict:
    held = {client.replace("_", "-"): {"roles": [role]} for client, role in roles.items()}
    return _signed_in(monkeypatch, preferred_username="testuser", sub="uuid-t",
                      resource_access={AUDIENCE: {"roles": ["read"]}, **held})


def _section(client, headers) -> str:
    page = client.get("/dashboard", headers=headers)
    assert page.status_code == 200
    return page.text[page.text.index('data-panel="mcp"'):page.text.index('data-panel="guide"')]


class TestTheSection:
    def test_nothing_of_it_while_the_gateway_is_off(self, client, test_user, registry):  # noqa: F811
        registry.write_text(MINE, encoding="utf-8")
        page = client.get("/dashboard", headers=web_auth_header(sub="testuser"))
        assert page.status_code == 200 and "Usage" in page.text and "mcp" not in page.text.lower()

    def test_it_is_a_tab_marked_beta_with_the_command_to_connect(self, client, test_user, behind, monkeypatch):  # noqa: F811
        behind.env.setenv("MCP_PUBLIC_URL", "https://gw.test/mcp") if hasattr(behind, "env") else \
            monkeypatch.setenv("MCP_PUBLIC_URL", "https://gw.test/mcp")
        headers = _me(monkeypatch, app_a="viewer")
        text = client.get("/dashboard", headers=headers).text
        tab = text[text.index('data-tab="mcp"'):]
        assert "beta" in tab[:tab.index("</button>")]
        section = _section(client, headers)
        assert ("claude mcp add --scope user --transport http --client-id llm_gateway_tools company https://gw.test/mcp; "
                "claude mcp login company --no-browser<") in section
        assert test_user.api_key not in section

    @pytest.mark.parametrize("named,shown", [
        ("acme-ai", "acme-ai"), ("", "company"), ("two words", "company"), ("x; rm -rf ~", "company"),
        ("--scope", "company"), ("a__b", "company"), ("a" * 33, "company"),
    ])
    def test_the_site_names_the_server_in_the_command(self, client, test_user, behind, monkeypatch, named, shown):  # noqa: F811
        monkeypatch.setenv("MCP_PUBLIC_URL", "https://gw.test/mcp")
        monkeypatch.setenv("MCP_CLIENT_NAME", named)
        section = _section(client, _me(monkeypatch))
        assert f"--client-id llm_gateway_tools {shown} https://gw.test/mcp; claude mcp login {shown} --no-browser<" in section
        warned = [c for c in mcp_preflight.check_settings(mcp_gateway.settings()) if c.name == "MCP_CLIENT_NAME"]
        assert bool(warned) == bool(named and named != shown)

    def test_only_the_applications_the_person_may_use_are_named(self, client, test_user, behind, monkeypatch):  # noqa: F811
        section = _section(client, _me(monkeypatch, app_a="viewer"))
        assert 'data-mcp-source="app-a"' in section and "app-b" not in section and "internal.test" not in section
        none = _section(client, _me(monkeypatch))
        assert 'id="mcp-sources-none"' in none and "app-a" not in none
        # Drawing it asks nobody.
        assert behind.a.requests == behind.a.gets == [] and behind.exchanges == []

    def test_a_server_that_is_off_is_offered_to_nobody_and_shown_to_its_owner(self, client, test_user, behind, monkeypatch):  # noqa: F811
        behind.register(MINE.replace('owners =', 'enabled = false\nowners ='))
        section = _section(client, _me(monkeypatch, app_a="viewer"))
        assert "data-mcp-source=" not in section
        assert 'data-mcp-owned="app-a"' in section and ">Off</span>" in section

    def test_only_its_owner_sees_the_card_of_a_server(self, client, test_user, behind, monkeypatch):  # noqa: F811
        assert 'id="mcp-owned"' not in _section(client, _me(monkeypatch, app_a="viewer"))
        behind.register(MINE)
        section = _section(client, _me(monkeypatch))       # an owner without a role there: the card, not the tools
        assert 'data-mcp-owned="app-a"' in section and 'data-mcp-owned="app-b"' not in section
        assert "data-mcp-source=" not in section

    def test_a_token_of_another_client_does_not_say_what_they_hold(self, client, test_user, behind, monkeypatch):  # noqa: F811
        """Only the web sign-in's token carries what Keycloak shows the
        gateway's client; the page does not ask, and does not say "nothing"."""
        headers = _signed_in(monkeypatch, preferred_username="testuser", sub="uuid-t", azp="llm_gateway_tools",
                             resource_access={AUDIENCE: {"roles": ["read"]}})
        section = _section(client, headers)
        assert "Could not be read from your sign-in" in section and "mcp-sources-none" not in section
        assert behind.asked == []

    def test_a_token_that_cannot_be_read_is_not_told_as_no_access(self, client, test_user, behind):  # noqa: F811
        section = _section(client, web_auth_header(sub="testuser"))
        assert "Could not be read from your sign-in" in section and "mcp-sources-none" not in section

    def test_a_fault_leaves_the_section_out_and_the_page_standing(self, client, test_user, behind, monkeypatch):  # noqa: F811
        headers = _me(monkeypatch, app_a="viewer")
        monkeypatch.setattr(mcp_view.mcp_gateway, "servers_for", lambda caller: 1 / 0)
        page = client.get("/dashboard", headers=headers)
        assert page.status_code == 200 and 'data-tab="mcp"' not in page.text

    def test_what_an_admin_wrote_is_escaped(self, client, test_user, behind, monkeypatch):  # noqa: F811
        behind.register(MINE.replace('owners =', 'title = "<script>x</script>"\nowners ='))
        section = _section(client, _me(monkeypatch, app_a="viewer"))
        assert "<script>x</script>" not in section and "&lt;script&gt;x" in section

    @pytest.mark.parametrize("allowed,client_id", [
        ([], "llm_gateway_tools"), (["llm_gateway", "llm_gateway_tools"], "llm_gateway_tools"),
        (["llm_gateway", "our-tools"], "our-tools"), (["llm_gateway"], "llm_gateway_tools"),
    ])
    def test_the_program_to_sign_in_with(self, allowed, client_id):
        assert mcp_view.tools_client({"allowed_clients": allowed, "client_id": "llm_gateway"}) == client_id


class TestAnOwnersChecks:
    def test_both_run_with_the_owners_own_sign_in(self, client, test_user, behind, monkeypatch, db_session):  # noqa: F811
        behind.register(MINE.replace('owners =', 'enabled = false\nowners ='))
        headers = _me(monkeypatch, app_a="viewer")
        tested = client.post("/dashboard/mcp-servers/app-a/test", headers=headers)
        assert tested.status_code == 200 and tested.json()["proved"] == "tools", tested.text
        checked = client.post("/dashboard/mcp-servers/app-a/contract", headers=headers).json()
        assert checked["complete"] and checked["manual"]
        assert {r["method"] for r in behind.a.requests} <= {"initialize", "tools/list"}       # no tool is called
        own = headers["Authorization"].removeprefix("Bearer ")
        assert all(own not in str(r["headers"]) for r in behind.a.requests)
        rows = [row for row in db_session.exec(select(AuditLog)).all() if "/dashboard/mcp-servers/" in str(row.model_dump())]
        assert len(rows) == 2 and all("testuser" in str(row.model_dump()) and own not in str(row.model_dump()) for row in rows)

    @pytest.mark.parametrize("kind", ["test", "contract"])
    def test_nobody_elses(self, client, test_user, behind, monkeypatch, kind):  # noqa: F811
        headers = _me(monkeypatch, app_a="viewer", app_b="viewer")
        other = client.post(f"/dashboard/mcp-servers/app-a/{kind}", headers=headers)       # a user of it, no owner
        absent = client.post(f"/dashboard/mcp-servers/nope/{kind}", headers=headers)
        assert other.status_code == absent.status_code == 404 and other.json() == absent.json()
        behind.register(MINE)
        assert client.post(f"/dashboard/mcp-servers/app-b/{kind}", headers=headers).status_code == 404
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "")
        assert client.post(f"/dashboard/mcp-servers/app-a/{kind}", headers=headers).status_code == 404
        assert behind.a.requests == behind.a.gets == behind.b.requests == []

    def test_an_api_key_and_another_site_do_not_open_it(self, client, test_user, behind, monkeypatch):  # noqa: F811
        behind.register(MINE)
        url = "/dashboard/mcp-servers/app-a/test"
        assert client.post(url, headers={"Authorization": f"Bearer {test_user.api_key}"}).status_code == 401
        crossed = {**_me(monkeypatch, app_a="viewer"), "Sec-Fetch-Site": "cross-site", "Origin": "https://evil.test"}
        assert client.post(url, headers=crossed).status_code == 403
        assert behind.a.requests == behind.a.gets == []

    def test_one_at_a_time_per_server(self, client, test_user, behind, monkeypatch):  # noqa: F811
        behind.register(MINE)
        headers = _me(monkeypatch, app_a="viewer")
        with mcp_view.one_check("app-a"):
            assert client.post("/dashboard/mcp-servers/app-a/test", headers=headers).status_code == 409
        assert client.post("/dashboard/mcp-servers/app-a/test", headers=headers).status_code == 200

    def test_the_points_no_read_can_show_are_the_owners_to_check(self, client, test_user, behind, monkeypatch):  # noqa: F811
        # An owner is the server's team: "ask its team" is the admin's wording.
        behind.register(MINE)
        section = _section(client, _me(monkeypatch, app_a="viewer"))
        assert "gwMcpResult[kind](box, r, true)" in section and "mine ? 'Check these yourself:'" in section
        admin = (ROOT / "app/templates/admin_mcp.html").read_text(encoding="utf-8")
        assert "showContract : show)(box, r)" in admin

    def test_an_owner_changes_nothing(self):
        # The address decides where an exchanged token goes: writing the registry stays the admin's.
        router = (ROOT / "app/routers/dashboard/mcp.py").read_text(encoding="utf-8")
        view = (ROOT / "app/services/mcp_view.py").read_text(encoding="utf-8")
        for source in (router, view):
            assert not re.search(r"mcp_servers\.(put|set_enabled|remove|save)\b", source)
        assert len(re.findall(r"^@router\.", router, re.M)) == 2


class TestAnAdminAssigns:
    def test_owners_are_written_shown_and_kept_by_the_form(self, client, admin_user, test_user, registry):  # noqa: F811
        assert _add(client, owners="testuser, admin").status_code == 200
        assert mcp_servers.get("orders").owners == ("testuser", "admin")
        card = client.get("/admin/mcp-servers/card", headers=_admin()).text
        assert "data-mcp-owners" in card and 'data-owners="testuser, admin"' in card
        assert 'name="owners"' in client.get("/admin/mcp", headers=_admin()).text
        client.post("/admin/mcp-servers/orders/enabled", headers=_admin(), data={"enabled": "on"})
        assert mcp_servers.get("orders").owners == ("testuser", "admin")

    def test_a_name_without_an_account_or_a_service_account_is_refused(self, client, admin_user, registry, db_session):  # noqa: F811
        db_session.add(User(username="batch", api_key="sk-batch", is_service_account=True))
        db_session.commit()
        for name in ("nobody", "batch"):
            refused = _add(client, owners=name)
            assert refused.status_code == 400 and name in refused.json()["detail"]
        assert not registry.exists()

    def test_an_owner_who_left_is_said_and_never_blocks_an_edit(self, client, admin_user, test_user, registry, db_session):  # noqa: F811
        registry.write_text('[servers.orders]\nurl = "https://orders.internal.test/mcp"\naudience = "orders-app"\n'
                            'owners = ["gone", "testuser"]\n', encoding="utf-8")
        test_user.is_disabled = True
        db_session.add(test_user)
        db_session.commit()
        card = client.get("/admin/mcp-servers/card", headers=_admin()).text
        assert "(no account)" in card and "(disabled)" in card
        edited = client.post("/admin/mcp-servers", headers=_admin(), data={
            "mode": "edit", "id": "orders", "url": "https://new.internal.test/mcp", "audience": "orders-app",
            "owners": "gone, testuser"})
        assert edited.status_code == 200 and mcp_servers.get("orders").owners == ("gone", "testuser")

    def test_no_owner_is_no_owner(self):
        assert mcp_servers.parse(REGISTRY)[0].owners == ()
        with pytest.raises(ValueError):
            mcp_servers.parse(REGISTRY.replace('audience = "app-a"', 'audience = "app-a"\nowners = "testuser"'))
