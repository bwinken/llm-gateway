"""A person an application names who has no gateway account yet
(``app/services/on_behalf_lookup.py``).

With ``ON_BEHALF_LOOKUP_ENABLED`` on, the gateway asks Keycloak once whether
the name is an enabled user holding a role that lets them use the gateway,
and makes the account when it is: what their first sign-in would have
required. Anything else is the refusal it was before."""

from __future__ import annotations

import inspect
from unittest.mock import patch

import httpx
import pytest
from sqlmodel import Session, select

from app.models.schema import AuditLog, UsageLog, User
from app.services import on_behalf_lookup as lookup
from tests.conftest import _test_engine, auth_header, make_httpx_response

REALM = "https://sso.example.test/realms/company"
ADMIN = "https://sso.example.test/admin/realms/company"
GATEWAY_CLIENT = "llm_gateway"
CLIENT_UUID = "c1c1c1c1-0000-4000-8000-000000000001"
HEADER = "X-On-Behalf-Of"
APP_KEY = "sk-chat-app"
_CHAT = {"model": "test-llm", "messages": [{"role": "user", "content": "Hi"}]}
_OK_CHAT = {
    "id": "c1", "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
}


def _kc_user(username: str, *, roles=("read",), enabled: bool = True, **fields) -> dict:
    return {
        "id": f"id-{username}", "username": username, "enabled": enabled,
        "firstName": username.capitalize(), "lastName": "Chen",
        "attributes": {"org_code": ["RD-7"]}, "_roles": list(roles), **fields,
    }


class Keycloak:
    """A realm that answers the four calls a lookup makes, and counts them."""

    def __init__(self, users: list[dict]):
        self.users = {u["username"]: u for u in users}
        self.requests: list[str] = []
        self.status: dict[str, int] = {}        # path suffix -> status to answer with
        self.raises: Exception | None = None
        self.exact = True                        # an older server ignores ``exact``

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
        if path == "/admin/realms/company/users":
            name = request.url.params.get("username", "")
            rows = [
                u for u in self.users.values()
                if (u["username"].lower() == name.lower() if self.exact else name.lower() in u["username"].lower())
            ]
            return httpx.Response(200, json=[{k: v for k, v in u.items() if k != "_roles"} for u in rows])
        if path == "/admin/realms/company/clients":
            return httpx.Response(200, json=[{"id": CLIENT_UUID, "clientId": request.url.params.get("clientId")}])
        if path.endswith(f"/role-mappings/clients/{CLIENT_UUID}/composite"):
            user_id = path.split("/users/")[1].split("/")[0]
            user = next(u for u in self.users.values() if u["id"] == user_id)
            return httpx.Response(200, json=[{"name": r} for r in user["_roles"]])
        return httpx.Response(404, json={})

    def client(self, s) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def asked_about_users(self) -> int:
        return sum(1 for p in self.requests if p.endswith("/users"))


@pytest.fixture()
def env(monkeypatch):
    for name, value in {
        "ON_BEHALF_LOOKUP_ENABLED": "true",
        "SSO_PROVIDER": "keycloak",
        "KEYCLOAK_ISSUER_URL": REALM,
        "KEYCLOAK_CLIENT_ID": GATEWAY_CLIENT,
        "OFFBOARDING_KEYCLOAK_URL": REALM,
        "OFFBOARDING_KEYCLOAK_CLIENT_ID": "llm-gateway-directory",
        "OFFBOARDING_KEYCLOAK_CLIENT_SECRET": "s3cret",
        "OFFBOARDING_KEYCLOAK_ORG_ATTR": "org_code",
    }.items():
        monkeypatch.setenv(name, value)
    lookup.reset()
    yield monkeypatch
    lookup.reset()


@pytest.fixture()
def realm(env):
    kc = Keycloak([
        _kc_user("alice"),
        _kc_user("bob", enabled=False),
        _kc_user("carol", roles=()),
        _kc_user("dave", roles=("user-subsidiary", "read")),
        _kc_user("erin", roles=("view-profile",)),
    ])
    with patch.object(lookup, "_http", kc.client):
        yield kc


@pytest.fixture()
def chat_app(db_session) -> User:
    user = User(
        username="chat-app", api_key=APP_KEY, is_service_account=True,
        concurrency_waived=True, acts_for_users=True, daily_limit_usd=50.0,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _for(name: str, key: str = APP_KEY) -> dict[str, str]:
    return {**auth_header(key), HEADER: name}


def _chat(client, headers):
    calls: list[str] = []

    async def fake_post(url, **kwargs):
        calls.append(url)
        return make_httpx_response(200, _OK_CHAT)

    with patch.object(client.__httpx_mock__, "post", side_effect=fake_post):
        resp = client.post("/v1/chat/completions", json=_CHAT, headers=headers)
    return resp, calls


def _account(name: str) -> User | None:
    with Session(_test_engine) as s:
        return s.exec(select(User).where(User.username == name)).first()


def _audit() -> list[AuditLog]:
    with Session(_test_engine) as s:
        return list(s.exec(select(AuditLog).order_by(AuditLog.id)).all())


# ── Off unless switched on ──

class TestOffUnlessSwitchedOn:
    def test_off_by_default_and_a_name_without_an_account_is_refused_as_before(self, client, db_session, chat_app, realm, env):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "")
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "sign in to the dashboard once" in resp.json()["detail"]
        assert calls == [] and realm.requests == [] and _account("alice") is None

    @pytest.mark.parametrize("raw", ["enforce", "keycloak", "2", "enabled"])
    def test_a_typo_never_turns_it_on(self, env, raw):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", raw)
        assert lookup.is_enabled() is False

    def test_it_needs_sign_in_to_be_keycloak(self, env):
        # The account it makes is the one the person's sign-in will find.
        assert lookup.unavailable_reason() is None
        env.setenv("SSO_PROVIDER", "authcenter")
        assert "SSO_PROVIDER" in lookup.unavailable_reason()

    def test_it_needs_the_checking_client(self, env):
        env.delenv("OFFBOARDING_KEYCLOAK_CLIENT_SECRET")
        assert "OFFBOARDING_KEYCLOAK_CLIENT_SECRET" in lookup.unavailable_reason()

    def test_it_works_while_the_leaver_check_is_off(self, env):
        env.setenv("OFFBOARDING_MODE", "")
        assert lookup.is_enabled() is True

    def test_a_setting_that_cannot_work_is_said_at_startup_and_does_not_stop_it(self, env):
        env.setenv("SSO_PROVIDER", "authcenter")
        with patch.object(lookup.logger, "error") as error:
            lookup.log_status()
        assert "nobody is looked up" in error.call_args.args[0]
        with patch.object(lookup, "settings", side_effect=RuntimeError("boom")), patch.object(lookup.logger, "error") as error:
            lookup.log_status()
        assert error.called


# ── What Keycloak says ──

class TestAsk:
    def test_an_enabled_user_with_the_role(self, realm):
        verdict = lookup.ask("alice")
        assert verdict.found and verdict.username == "alice"
        assert (verdict.display_name, verdict.org_code, verdict.affiliation) == ("Alice Chen", "RD-7", "parent")

    def test_the_other_answers(self, realm):
        assert lookup.ask("nobody").status == lookup.UNKNOWN
        assert lookup.ask("bob").status == lookup.DISABLED
        assert lookup.ask("carol").status == lookup.NO_ROLE
        # A role of another kind is not one that lets a person in.
        assert lookup.ask("erin").status == lookup.NO_ROLE

    def test_the_name_must_be_keycloaks_own_spelling(self, realm):
        # The account would be made under a name the next request misses.
        verdict = lookup.ask("Alice")
        assert verdict.status == lookup.SPELLING and verdict.username == "alice"

    def test_a_server_that_ignores_exact_finds_nobody_by_a_part_of_a_name(self, realm):
        realm.exact = False
        assert lookup.ask("ali").status == lookup.UNKNOWN
        assert lookup.ask("alice").found

    def test_the_roles_are_the_sites_lists(self, realm, env):
        env.setenv("KEYCLOAK_USER_ROLES", "read,user-parent")
        env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        # Still holding the old role while being renamed: a subsidiary's.
        assert lookup.ask("dave").affiliation == "subsidiary"
        env.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        assert lookup.ask("alice").status == lookup.NO_ROLE

    def test_an_admin_role_alone_lets_a_person_in_as_on_the_web(self, realm):
        realm.users["carol"]["_roles"] = ["admin"]
        verdict = lookup.ask("carol")
        assert verdict.found and verdict.affiliation == ""

    def test_the_department_is_read_only_when_its_attribute_is_named(self, realm, env):
        env.delenv("OFFBOARDING_KEYCLOAK_ORG_ATTR")
        assert lookup.ask("alice").org_code == ""

    def test_the_effective_roles_are_asked_for_the_gateways_client(self, realm):
        lookup.ask("alice")
        assert realm.requests[-1] == f"/admin/realms/company/users/id-alice/role-mappings/clients/{CLIENT_UUID}/composite"
        # The client's internal id is looked up once per worker.
        lookup.ask("alice")
        assert sum(1 for p in realm.requests if p.endswith("/clients")) == 1

    @pytest.mark.parametrize("suffix, status, says", [
        ("/protocol/openid-connect/token", 401, "sign-in"),
        ("/users", 403, "view-users"),
        ("/clients", 403, "view-clients"),
        ("/composite", 500, "HTTP 500"),
    ])
    def test_a_refusal_names_the_status_and_never_the_body_or_the_secret(self, realm, suffix, status, says):
        realm.status[suffix] = status
        with pytest.raises(lookup.LookupFailed) as failed:
            lookup.ask("alice")
        text = str(failed.value)
        assert says in text and "top-secret" not in text and "s3cret" not in text

    def test_a_timeout_is_told_by_its_type(self, realm):
        realm.raises = httpx.ReadTimeout("")
        with pytest.raises(lookup.LookupFailed, match="ReadTimeout"):
            lookup.ask("alice")

    def test_a_user_without_the_enabled_field_is_not_relied_on(self, realm):
        del realm.users["alice"]["enabled"]
        with pytest.raises(lookup.LookupFailed, match="enabled"):
            lookup.ask("alice")

    def test_it_only_reads(self, realm):
        lookup.ask("alice")
        src = inspect.getsource(lookup)
        assert ".put(" not in src and ".delete(" not in src and ".patch(" not in src
        # The one POST is the checking client's own sign-in.
        assert src.count(".post(") == 0  # it is offboarding.sign_in's


# ── On the request path ──

class TestTheAccountIsMade:
    def test_the_request_is_served_and_billed_to_the_new_account(self, client, db_session, chat_app, realm):
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 200 and len(calls) == 1
        alice = _account("alice")
        assert alice is not None and not alice.is_service_account
        assert (alice.display_name, alice.org_code, alice.affiliation) == ("Alice Chen", "RD-7", "parent")
        with Session(_test_engine) as s:
            [row] = s.exec(select(UsageLog)).all()
        assert (row.user_id, row.via_user_id) == (alice.id, chat_app.id)

    def test_it_gets_what_a_first_sign_in_gives_and_nothing_more(self, client, chat_app, realm):
        _chat(client, _for("alice"))
        alice = _account("alice")
        # The default daily limit, no cloud access, not waived: the person's
        # own switches decide, and nobody set any.
        from app.core.config import get_default_daily_limit
        assert alice.daily_limit_usd == get_default_daily_limit()
        assert (alice.can_use_azure, alice.can_use_bedrock, alice.concurrency_waived) == (False, False, False)

    def test_keycloak_is_asked_once_for_a_person(self, client, chat_app, realm):
        _chat(client, _for("alice"))
        asked = len(realm.requests)
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 200 and len(realm.requests) == asked

    def test_it_is_in_the_audit_log_under_the_service_account(self, client, chat_app, realm):
        _chat(client, _for("alice"))
        _chat(client, _for("alice"))
        [row] = _audit()
        alice = _account("alice")
        assert (row.actor, row.method, row.route, row.status) == ("chat-app", "API", "on-behalf:account-created", 201)
        assert row.path == f"/admin/users/{alice.id}" and '"target": "alice"' in row.detail
        assert "affiliation" in row.detail

    def test_the_person_then_signs_in_to_that_account(self, client, db_session, chat_app, realm):
        _chat(client, _for("alice"))
        from app.core import auth

        with Session(_test_engine) as s:
            same = auth._sync_user(s, "alice", "Alice Chen", "RD-7", affiliation="parent")
        assert same.id == _account("alice").id

    def test_a_subsidiarys_person_is_recorded_as_one(self, client, chat_app, realm, env):
        env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        resp, _ = _chat(client, _for("dave"))
        assert resp.status_code == 200 and _account("dave").affiliation == "subsidiary"

    def test_a_person_with_an_account_is_never_asked_about(self, client, db_session, chat_app, realm):
        db_session.add(User(username="zoe", api_key="sk-zoe"))
        db_session.commit()
        resp, _ = _chat(client, _for("zoe"))
        assert resp.status_code == 200 and realm.requests == []

    def test_a_disabled_account_stays_refused_whatever_keycloak_says(self, client, db_session, chat_app, realm):
        db_session.add(User(username="alice", api_key="sk-alice", is_disabled=True))
        db_session.commit()
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "disabled" in resp.json()["detail"] and realm.requests == []

    def test_two_first_requests_at_once_make_one_account(self, client, db_session, chat_app, realm):
        # The second finds the row the first made while Keycloak answered.
        real = lookup.resolve

        def resolve_while_another_makes_it(name):
            verdict = real(name)
            with Session(_test_engine) as s:
                s.add(User(username=name, api_key="sk-made-meanwhile"))
                s.commit()
            return verdict

        with patch.object(lookup, "resolve", resolve_while_another_makes_it):
            resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 200
        with Session(_test_engine) as s:
            assert len(s.exec(select(User).where(User.username == "alice")).all()) == 1
        assert _audit() == []  # the request that made it wrote the row


class TestRefused:
    @pytest.mark.parametrize("name", ["nobody", "bob", "carol", "Alice"])
    def test_nobody_is_provisioned_and_the_application_is_not_told_which_it_was(self, client, chat_app, realm, name):
        resp, calls = _chat(client, _for(name))
        assert resp.status_code == 403 and calls == []
        detail = resp.json()["detail"]
        assert "does not list that name" in detail
        # Not whether Keycloak knows the name, has it disabled or how it is spelt.
        assert "disabled" not in detail and "'alice'" not in detail
        assert _account(name) is None and _account(name.lower()) is None and _audit() == []

    def test_the_log_says_which(self, client, chat_app, realm):
        from app.core import deps

        with patch.object(deps.logger, "warning") as warning:
            _chat(client, _for("bob"))
        assert any("disabled at Keycloak" in str(c.args) for c in warning.call_args_list)

    def test_a_service_account_at_keycloak_is_still_no_user(self, client, db_session, chat_app, realm):
        # A name that is a service account here never reaches the lookup.
        db_session.add(User(username="alice", api_key="sk-svc", is_service_account=True))
        db_session.commit()
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "service account" in resp.json()["detail"] and realm.requests == []

    def test_only_a_service_account_that_acts_for_users_can_cause_a_lookup(self, client, db_session, chat_app, realm, test_user):
        # A person's key is served as that person, header or not.
        resp, _ = _chat(client, _for("alice", key=test_user.api_key))
        assert resp.status_code == 200 and realm.requests == [] and _account("alice") is None

    def test_an_account_endpoint_never_looks_anybody_up(self, client, chat_app, realm):
        resp = client.get("/v1/me", headers=_for("alice"))
        assert resp.status_code == 403 and realm.requests == [] and _account("alice") is None


class TestKeycloakCannotBeAsked:
    def test_it_is_a_503_to_retry_and_never_an_account(self, client, chat_app, realm):
        realm.raises = httpx.ConnectError("no route to sso.example.test")
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 503 and calls == []
        assert resp.headers["retry-after"] == str(int(lookup.BREAKER_S))
        # Nothing of where Keycloak is, or why.
        assert "sso.example.test" not in resp.text and "ConnectError" not in resp.text
        assert _account("alice") is None and _audit() == []

    def test_after_a_failure_keycloak_is_left_alone_for_a_while(self, client, chat_app, realm):
        realm.raises = httpx.ReadTimeout("")
        _chat(client, _for("alice"))
        asked = len(realm.requests)
        realm.raises = None
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 503 and len(realm.requests) == asked
        with patch.object(lookup.time, "monotonic", return_value=lookup.time.monotonic() + lookup.BREAKER_S + 1):
            resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 200

    def test_people_with_an_account_are_served_while_keycloak_is_down(self, client, db_session, chat_app, realm):
        db_session.add(User(username="zoe", api_key="sk-zoe"))
        db_session.commit()
        realm.raises = httpx.ConnectError("down")
        resp, _ = _chat(client, _for("zoe"))
        assert resp.status_code == 200


class TestBounded:
    def test_a_no_is_remembered(self, realm):
        assert lookup.resolve("nobody").status == lookup.UNKNOWN
        asked = len(realm.requests)
        assert lookup.resolve("nobody").status == lookup.UNKNOWN
        assert len(realm.requests) == asked

    def test_and_asked_again_later(self, realm):
        lookup.resolve("carol")
        realm.users["carol"]["_roles"] = ["read"]
        assert lookup.resolve("carol").status == lookup.NO_ROLE
        with patch.object(lookup.time, "monotonic", return_value=lookup.time.monotonic() + lookup.NEGATIVE_TTL_S + 1):
            assert lookup.resolve("carol").found

    def test_a_yes_is_not_remembered_here(self, realm):
        # The account is what remembers it; a person removed at Keycloak
        # before their account was made must not be let in from a cache.
        assert lookup.resolve("alice").found
        realm.users["alice"]["enabled"] = False
        assert lookup.resolve("alice").status == lookup.DISABLED

    def test_at_most_so_many_a_minute(self, realm):
        for i in range(lookup.MAX_PER_MINUTE):
            assert lookup.resolve(f"nobody-{i}").status == lookup.UNKNOWN
        asked = realm.asked_about_users()
        verdict = lookup.resolve("alice")
        assert verdict.status == lookup.UNAVAILABLE and realm.asked_about_users() == asked

    def test_at_most_so_many_at_once(self, realm):
        held = [lookup._slots.acquire(blocking=False) for _ in range(lookup.MAX_CONCURRENT)]
        try:
            assert all(held)
            assert lookup.resolve("alice").status == lookup.UNAVAILABLE and realm.requests == []
        finally:
            for _ in held:
                lookup._slots.release()
        assert lookup.resolve("alice").found

    def test_the_cache_cannot_grow_without_end(self, realm):
        with patch.object(lookup, "MAX_PER_MINUTE", 10**6), patch.object(lookup, "_CACHE_MAX", 50):
            for i in range(120):
                lookup.resolve(f"nobody-{i}")
            assert len(lookup._negative) <= 50

    def test_it_never_raises_into_the_request(self, realm):
        with patch.object(lookup, "ask", side_effect=RuntimeError("boom")):
            assert lookup.resolve("alice").status == lookup.UNAVAILABLE

    def test_no_connection_is_held_while_keycloak_answers(self):
        from app.core import deps

        src = inspect.getsource(deps._looked_up)
        assert src.index("session.close()") < src.index("on_behalf_lookup.resolve(")

    def test_the_service_knows_no_request_and_no_database(self):
        src = inspect.getsource(lookup)
        assert "Session" not in src and "fastapi" not in src and "engine" not in src
