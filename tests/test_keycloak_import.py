"""The people Keycloak already lets in get an account here, in one go
(``app/services/keycloak_import.py``, run by ``scripts/keycloak_import.py``):
the members of the groups that hold a role of the gateway's client, each as
a first sign-in would make them, and nobody else touched."""

from __future__ import annotations

import inspect

import httpx
import pytest
from sqlmodel import select

from app.models.schema import AuditLog, User
from app.services import keycloak_import as kc_import
from app.services import on_behalf_lookup
from tests.conftest import auth_header

REALM = "https://sso.example.test/realms/company"
ADMIN = "/admin/realms/company"
CLIENT_UUID = "c1c1c1c1-0000-4000-8000-000000000001"


def _user(username: str, *, roles=("read",), enabled: bool = True, **fields) -> dict:
    return {
        "id": f"id-{username}", "username": username, "enabled": enabled,
        "firstName": username.capitalize(), "lastName": "Chen",
        "attributes": {"org_code": ["RD-7"]}, "_roles": list(roles), **fields,
    }


class Keycloak:
    """A realm with groups: which roles each holds, its members and the
    groups below it."""

    def __init__(self):
        self.roles = {"read", "admin"}                    # the client's roles
        self.groups: dict[str, dict] = {}                 # id -> {path, roles, members, children}
        self.users: dict[str, dict] = {}
        self.requests: list[str] = []
        self.status: dict[str, int] = {}
        self.raises: Exception | None = None
        self.has_children_path = True                     # Keycloak 23 and later

    def group(self, gid: str, *, roles=(), members=(), children=()) -> None:
        self.groups[gid] = {"path": f"/{gid}", "roles": list(roles), "children": list(children),
                            "members": [m["username"] for m in members]}
        for m in members:
            self.users[m["username"]] = m

    def _rep(self, gid: str, *, nested: bool = False) -> dict:
        g = self.groups[gid]
        out = {"id": gid, "name": gid, "path": g["path"]}
        if nested:
            out["subGroups"] = [self._rep(c, nested=True) for c in g["children"]]
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if self.raises is not None:
            raise self.raises
        for suffix, status in self.status.items():
            if path.endswith(suffix):
                return httpx.Response(status, json={"error": "refused", "secret": "top-secret"})
        if path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        first = int(request.url.params.get("first", 0))
        size = int(request.url.params.get("max", 100))
        rest = path.removeprefix(ADMIN)
        if rest == "/clients":
            return httpx.Response(200, json=[{"id": CLIENT_UUID, "clientId": request.url.params.get("clientId")}])
        if rest.startswith(f"/clients/{CLIENT_UUID}/roles/"):
            role, _, tail = rest.removeprefix(f"/clients/{CLIENT_UUID}/roles/").partition("/")
            if role not in self.roles:
                return httpx.Response(404, json={})
            if not tail:
                return httpx.Response(200, json={"name": role})
            rows = [self._rep(gid) for gid, g in self.groups.items() if role in g["roles"]]
            return httpx.Response(200, json=rows[first:first + size])
        if rest.startswith("/groups/"):
            gid, _, tail = rest.removeprefix("/groups/").partition("/")
            if tail == "children":
                if not self.has_children_path:
                    return httpx.Response(404, json={})
                rows = [self._rep(c) for c in self.groups[gid]["children"]]
                return httpx.Response(200, json=rows[first:first + size])
            if tail == "members":
                assert request.url.params.get("briefRepresentation") == "false"
                rows = [{k: v for k, v in self.users[name].items() if k != "_roles"}
                        for name in self.groups[gid]["members"]]
                return httpx.Response(200, json=rows[first:first + size])
            return httpx.Response(200, json=self._rep(gid, nested=True))
        if rest.endswith(f"/role-mappings/clients/{CLIENT_UUID}/composite"):
            user_id = rest.split("/users/")[1].split("/")[0]
            user = next(u for u in self.users.values() if u["id"] == user_id)
            return httpx.Response(200, json=[{"name": r} for r in user["_roles"]])
        return httpx.Response(404, json={})

    def client(self, s) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture()
def realm(monkeypatch):
    for name, value in {
        "SSO_PROVIDER": "keycloak",
        "KEYCLOAK_ISSUER_URL": REALM,
        "KEYCLOAK_CLIENT_ID": "llm_gateway",
        "OFFBOARDING_KEYCLOAK_URL": REALM,
        "OFFBOARDING_KEYCLOAK_CLIENT_ID": "llm-gateway-directory",
        "OFFBOARDING_KEYCLOAK_CLIENT_SECRET": "s3cret",
        "OFFBOARDING_KEYCLOAK_ORG_ATTR": "org_code",
    }.items():
        monkeypatch.setenv(name, value)
    on_behalf_lookup.reset()
    kc = Keycloak()
    kc.group("llm-gateway-users", roles=["read"], members=[
        _user("alice"), _user("bob", enabled=False), _user("carol"),
    ])
    kc.group("llm-gateway-admins", roles=["admin"], members=[_user("alice"), _user("root", roles=("admin",))])
    kc.group("unrelated", members=[_user("mallory", roles=())])
    monkeypatch.setattr(kc_import.offboarding, "_http", kc.client)
    yield kc
    on_behalf_lookup.reset()


def _add(db_session, username: str, **fields) -> User:
    user = User(username=username, api_key=f"sk-{username}", **fields)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _names(db_session) -> set[str]:
    db_session.expire_all()
    return set(db_session.exec(select(User.username)).all())


def _run(db_session) -> list[str]:
    listing = kc_import.read()
    return kc_import.apply(db_session, kc_import.plan(db_session, listing.people))


class TestWhoIsRead:
    def test_the_members_of_the_groups_with_a_role(self, realm):
        listing = kc_import.read()
        assert [p.username for p in listing.people] == ["alice", "carol", "root"]
        assert listing.groups == {"/llm-gateway-admins": ("admin",), "/llm-gateway-users": ("read",)}
        assert listing.members == {"/llm-gateway-users": 3, "/llm-gateway-admins": 2}
        alice = listing.people[0]
        assert alice.groups == ("/llm-gateway-admins", "/llm-gateway-users")
        assert (alice.display_name, alice.org_code, alice.affiliation) == ("Alice Chen", "RD-7", "parent")
        # A group without a role is never opened.
        assert not any("/groups/unrelated" in path for path in realm.requests)

    def test_a_disabled_user_and_a_clients_own_user_get_no_account(self, realm):
        realm.group("bots", roles=["read"], members=[
            _user("service-account-batch", serviceAccountClientId="batch"),
        ])
        skipped = dict(kc_import.read().skipped)
        assert skipped == {"bob": kc_import.DISABLED, "service-account-batch": kc_import.CLIENT_USER}

    @pytest.mark.parametrize("has_children_path", [True, False])
    def test_a_group_below_a_group_with_the_role_inherits_it(self, realm, has_children_path):
        realm.has_children_path = has_children_path
        realm.group("team-a-leads", members=[_user("erin")])
        realm.group("team-a", members=[_user("dave")], children=["team-a-leads"])
        realm.groups["llm-gateway-users"]["children"] = ["team-a"]
        listing = kc_import.read()
        assert {"dave", "erin"} <= {p.username for p in listing.people}
        assert listing.groups["/team-a-leads"] == ("read",)

    def test_the_roles_are_the_sites_lists_and_say_the_affiliation(self, realm, monkeypatch):
        monkeypatch.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        monkeypatch.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        realm.roles = {"user-parent", "user-subsidiary", "admin"}
        realm.groups["llm-gateway-users"]["roles"] = ["user-parent"]
        for name in ("alice", "carol"):
            realm.users[name]["_roles"] = ["user-parent"]
        realm.group("subsidiary", roles=["user-subsidiary"], members=[
            _user("sam", roles=("user-subsidiary",)), _user("carol", roles=("user-parent", "user-subsidiary")),
        ])
        by_name = {p.username: p.affiliation for p in kc_import.read().people}
        assert by_name == {"alice": "parent", "carol": "subsidiary", "sam": "subsidiary", "root": ""}

    def test_a_member_whose_effective_roles_give_nothing_is_skipped(self, realm):
        # What a token would carry decides, as at a sign-in: never the group alone.
        realm.users["carol"]["_roles"] = []
        listing = kc_import.read()
        assert "carol" not in {p.username for p in listing.people}
        assert ("carol", kc_import.NO_ROLE) in listing.skipped

    def test_a_listed_role_the_client_does_not_have_is_said(self, realm, monkeypatch):
        monkeypatch.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        listing = kc_import.read()
        assert any("no role 'user-subsidiary'" in note for note in listing.notes)
        assert len(listing.people) == 3

    def test_more_members_than_a_page_are_all_read(self, realm, monkeypatch):
        monkeypatch.setattr(kc_import, "_PAGE", 2)
        realm.group("big", roles=["read"], members=[_user(f"u{i}") for i in range(5)])
        assert {f"u{i}" for i in range(5)} <= {p.username for p in kc_import.read().people}


class TestKeycloakCannotBeRead:
    def test_no_role_of_the_lists_at_the_client_is_not_nobody_to_add(self, realm):
        realm.roles = set()
        with pytest.raises(kc_import.ImportFailed, match="none of the roles"):
            kc_import.read()

    def test_a_refusal_names_the_status_and_never_the_secret(self, realm):
        realm.status["/members"] = 403
        with pytest.raises(kc_import.ImportFailed) as exc:
            kc_import.read()
        assert "HTTP 403" in str(exc.value) and "view-users" in str(exc.value)
        assert "top-secret" not in str(exc.value) and "s3cret" not in str(exc.value)

    def test_a_timeout_is_said_by_its_type(self, realm):
        realm.raises = httpx.ReadTimeout("")
        with pytest.raises(kc_import.ImportFailed, match="ReadTimeout"):
            kc_import.read()

    def test_a_user_without_the_enabled_field_is_not_guessed(self, realm):
        del realm.users["carol"]["enabled"]
        with pytest.raises(kc_import.ImportFailed, match="enabled"):
            kc_import.read()

    def test_settings_missing(self, realm, monkeypatch):
        monkeypatch.delenv("OFFBOARDING_KEYCLOAK_CLIENT_SECRET")
        with pytest.raises(kc_import.ImportFailed, match="OFFBOARDING_KEYCLOAK_CLIENT_SECRET"):
            kc_import.read()


class TestTheAccounts:
    def test_each_is_the_account_a_first_sign_in_makes(self, client, db_session, realm):
        assert _run(db_session) == ["alice", "carol", "root"]
        db_session.expire_all()
        alice = db_session.exec(select(User).where(User.username == "alice")).one()
        assert (alice.display_name, alice.org_code, alice.affiliation) == ("Alice Chen", "RD-7", "parent")
        assert not alice.can_use_azure and not alice.can_use_bedrock and not alice.is_service_account
        assert not alice.is_disabled and alice.api_key
        assert client.get("/v1/me", headers=auth_header(alice.api_key)).status_code == 200
        assert not {"bob", "mallory"} & _names(db_session)

    def test_reading_and_planning_write_nothing(self, db_session, realm):
        planned = kc_import.plan(db_session, kc_import.read().people)
        assert [p.username for p in planned.new] == ["alice", "carol", "root"]
        assert _names(db_session) == set()

    def test_a_person_with_an_account_is_left_as_they_are(self, db_session, realm):
        before = _add(db_session, "alice", display_name="A.", org_code="OLD", daily_limit_usd=77.0, is_disabled=True)
        planned = kc_import.plan(db_session, kc_import.read().people)
        assert planned.existing == ["alice"]
        assert kc_import.apply(db_session, planned) == ["carol", "root"]
        db_session.expire_all()
        alice = db_session.get(User, before.id)
        assert (alice.display_name, alice.org_code, alice.daily_limit_usd, alice.is_disabled) == ("A.", "OLD", 77.0, True)
        assert alice.api_key == "sk-alice"

    def test_a_second_run_adds_only_who_joined_since(self, db_session, realm):
        _run(db_session)
        assert _run(db_session) == []
        realm.group("newcomers", roles=["read"], members=[_user("nina")])
        assert _run(db_session) == ["nina"]

    def test_nobody_is_removed_or_disabled_for_being_in_no_group(self, db_session, realm):
        _run(db_session)
        gone = _add(db_session, "zed")
        realm.groups["llm-gateway-users"]["members"].remove("carol")
        assert _run(db_session) == []
        db_session.expire_all()
        assert {"carol", "zed"} <= _names(db_session)
        assert not db_session.get(User, gone.id).is_disabled

    def test_a_service_accounts_name_and_another_spelling_are_refused(self, db_session, realm):
        _add(db_session, "carol", is_service_account=True)
        _add(db_session, "Alice")
        planned = kc_import.plan(db_session, kc_import.read().people)
        assert dict(planned.refused) == {"carol": kc_import.SERVICE_ACCOUNT, "alice": kc_import.SPELLING}
        assert kc_import.apply(db_session, planned) == ["root"]
        assert _names(db_session) == {"carol", "Alice", "root"}

    def test_each_account_made_is_in_the_audit_log(self, db_session, realm):
        _add(db_session, "carol")
        _run(db_session)
        db_session.expire_all()
        rows = db_session.exec(select(AuditLog).where(AuditLog.actor == "job:keycloak_import")).all()
        assert len(rows) == 2
        alice = db_session.exec(select(User).where(User.username == "alice")).one()
        row = next(r for r in rows if r.path == f"/admin/users/{alice.id}")
        assert "alice" in str(row.detail) and "llm-gateway-users" in str(row.detail)
        assert alice.api_key not in str(row.detail)


class TestWhereItRuns:
    def test_accounts_are_made_by_the_sign_ins_own_function(self):
        src = inspect.getsource(kc_import.apply)
        assert "auth._sync_user(" in src and "User(" not in src

    def test_it_is_a_script_and_nothing_in_the_gateway_calls_it(self):
        # Never a job and never on the request path: nothing under app/ imports it.
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        users = [
            p.relative_to(root).as_posix() for p in (root / "app").rglob("*.py")
            if "keycloak_import" in p.read_text(encoding="utf-8") and p.name != "keycloak_import.py"
        ]
        assert users == []

    def test_keycloak_is_read_before_the_database(self):
        script = (kc_import.__file__.replace("app/services/keycloak_import.py", "scripts/keycloak_import.py"))
        src = open(script, encoding="utf-8").read()
        assert src.index("keycloak_import.read(s)") < src.index("Session(engine)")
