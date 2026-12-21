"""A person an application names who has no gateway account yet
(``app/services/on_behalf_lookup.py``).

With ``ON_BEHALF_LOOKUP_ENABLED`` on, the gateway asks the AD detector's API
once whether the name is an enabled person holding a role that lets them use
the gateway, and makes the account when it is: what their first sign-in
would have required. Anything else is the refusal it was before."""

from __future__ import annotations

import inspect
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest
from sqlmodel import Session, select

from app.models.schema import AuditLog, UsageLog, User
from app.services import on_behalf_lookup as lookup
from tests.conftest import _test_engine, auth_header, make_httpx_response

REALM = "https://keycloak.test/realms/company"
API = "https://directory.test/directory/v1"
GATEWAY_CLIENT = "llm_gateway"
MODULE_CLIENT = "llm-gateway-directory"
HEADER = "X-On-Behalf-Of"
APP_KEY = "sk-chat-app"
_CHAT = {"model": "test-llm", "messages": [{"role": "user", "content": "Hi"}]}
_OK_CHAT = {
    "id": "c1", "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
}


def _roles(*names: str, client: str = GATEWAY_CLIENT) -> list[dict]:
    return [{"client_id": client, "name": name} for name in names]


def _person(username: str, *, roles=("read",), enabled: bool = True, **fields) -> dict:
    return {
        "guid": f"guid-{username.lower()}", "username": username, "enabled": enabled, "rev": 1,
        "display_name": f"{username.capitalize()} Chen", "org_code": "RD-7", "roles": _roles(*roles), **fields,
    }


class Directory:
    """The detector's API and the realm its client signs in at: the two
    calls a lookup makes, answered and counted."""

    def __init__(self, people: list[dict]):
        self.people = {p["username"]: p for p in people}
        self.extra: list[dict] = []             # listed besides, e.g. a second person of one name
        self.requests: list[str] = []
        self.seen: list[httpx.Request] = []
        self.status: dict[str, int] = {}        # path suffix -> status to answer with
        self.raises: Exception | None = None
        self.exact = True                        # an API that matches by a part of the name instead
        self.body: object | None = None          # answered in place of the list

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        self.seen.append(request)
        if self.raises is not None:
            raise self.raises
        for suffix, status in self.status.items():
            if path.endswith(suffix):
                return httpx.Response(status, json={"error": "refused", "secret": "top-secret"})
        if path.endswith("/protocol/openid-connect/token"):
            return httpx.Response(200, json={"access_token": "module-token"})
        if path == "/directory/v1/users":
            if self.body is not None:
                return httpx.Response(200, json=self.body)
            name = request.url.params.get("username", "")
            rows = [
                p for p in [*self.people.values(), *self.extra]
                if (p["username"].lower() == name.lower() if self.exact else name.lower() in p["username"].lower())
            ]
            return httpx.Response(200, json={"users": rows, "next_cursor": None})
        return httpx.Response(404, json={})

    def client(self, s) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def asked_about_users(self) -> int:
        return sum(1 for p in self.requests if p.endswith("/users"))


@pytest.fixture()
def env(monkeypatch):
    for name in (
        "AD_DETECTOR_WEBHOOK_SECRET_NEXT", "AD_DETECTOR_WEBHOOK_NAME", "AD_DETECTOR_CA_FILE", "AD_DETECTOR_MODE",
        "AD_DETECTOR_LEAVER_ORG_CODES", "OFFBOARDING_MODE", "OFFBOARDING_KEYCLOAK_URL",
        "OFFBOARDING_KEYCLOAK_CLIENT_ID", "OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "OFFBOARDING_KEYCLOAK_ORG_ATTR",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "ON_BEHALF_LOOKUP_ENABLED": "true",
        "KEYCLOAK_ISSUER_URL": REALM,
        "KEYCLOAK_CLIENT_ID": GATEWAY_CLIENT,
        "AD_DETECTOR_ENABLED": "true",
        "AD_DETECTOR_WEBHOOK_SECRET": "test-webhook-secret-0123456789",
        "AD_DETECTOR_KEYCLOAK_URL": REALM,
        "AD_DETECTOR_KEYCLOAK_CLIENT_ID": MODULE_CLIENT,
        "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET": "s3cret",
        "AD_DETECTOR_API_URL": API,
    }.items():
        monkeypatch.setenv(name, value)
    lookup.reset()
    yield monkeypatch
    lookup.reset()


@pytest.fixture()
def directory(env):
    fake = Directory([
        _person("alice"),
        _person("bob", enabled=False),
        _person("carol", roles=()),
        _person("dave", roles=("user-subsidiary", "read")),
        _person("erin", roles=("view-profile",)),
    ])
    with patch.object(lookup, "_http", fake.client):
        yield fake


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
    def test_off_by_default_and_a_name_without_an_account_is_refused_as_before(self, client, db_session, chat_app, directory, env):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "")
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "sign in to the dashboard once" in resp.json()["detail"]
        assert calls == [] and directory.requests == [] and _account("alice") is None

    @pytest.mark.parametrize("raw", ["enforce", "keycloak", "2", "enabled"])
    def test_a_typo_never_turns_it_on(self, env, raw):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", raw)
        assert lookup.is_enabled() is False

    def test_no_setting_names_the_provider(self, env):
        # The account it makes is the one the person's sign-in will find,
        # and sign-in is Keycloak's: its switch and the module are all it needs.
        env.delenv("SSO_PROVIDER", raising=False)
        assert lookup.unavailable_reason() is None

    def test_it_depends_on_the_ad_detector_module(self, client, chat_app, directory, env):
        # The owner's decision (2026-12-21): the lookup is the module's. With
        # the module not served nobody is looked up, and the name is the 403
        # it was before the lookup existed.
        env.setenv("AD_DETECTOR_ENABLED", "")
        assert "the AD detector module is not served" in lookup.unavailable_reason()
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "sign in to the dashboard once" in resp.json()["detail"]
        assert calls == [] and directory.requests == [] and _account("alice") is None

    @pytest.mark.parametrize("setting", [
        "AD_DETECTOR_KEYCLOAK_URL", "AD_DETECTOR_KEYCLOAK_CLIENT_ID", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET",
        "AD_DETECTOR_API_URL",
    ])
    def test_it_needs_the_modules_client_and_the_api(self, env, setting):
        env.delenv(setting)
        assert setting in lookup.unavailable_reason() and lookup.is_enabled() is False

    def test_nothing_of_the_leaver_check_is_read(self, env):
        # It read Keycloak's Admin API with the leaver check's client before:
        # no setting of that client is needed now, and none stands in for
        # the module's.
        assert lookup.is_enabled() is True
        env.delenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET")
        for name, value in {
            "OFFBOARDING_KEYCLOAK_URL": REALM, "OFFBOARDING_KEYCLOAK_CLIENT_ID": "leaver-check",
            "OFFBOARDING_KEYCLOAK_CLIENT_SECRET": "another-secret",
        }.items():
            env.setenv(name, value)
        assert lookup.is_enabled() is False
        assert "offboarding" not in inspect.getsource(lookup)

    def test_a_setting_that_cannot_work_is_said_at_startup_and_does_not_stop_it(self, env):
        env.delenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET")
        with patch.object(lookup.logger, "error") as error:
            lookup.log_status()
        assert "nobody is looked up" in error.call_args.args[0]
        with patch.object(lookup, "settings", side_effect=RuntimeError("boom")), patch.object(lookup.logger, "error") as error:
            lookup.log_status()
        assert error.called


# ── What the directory says ──

class TestAsk:
    def test_an_enabled_user_with_the_role(self, directory):
        verdict = lookup.ask("alice")
        assert verdict.found and verdict.username == "alice"
        assert (verdict.display_name, verdict.org_code, verdict.affiliation) == ("Alice Chen", "RD-7", "parent")

    def test_the_other_answers(self, directory):
        assert lookup.ask("nobody").status == lookup.UNKNOWN
        assert lookup.ask("bob").status == lookup.DISABLED
        assert lookup.ask("carol").status == lookup.NO_ROLE
        # A role of another kind is not one that lets a person in.
        assert lookup.ask("erin").status == lookup.NO_ROLE

    def test_the_name_must_be_the_accounts_own_spelling(self, directory):
        # The account would be made under a name the next request misses.
        verdict = lookup.ask("Alice")
        assert verdict.status == lookup.SPELLING and verdict.username == "alice"

    def test_the_account_is_the_lower_case_name_whatever_the_directory_writes(self, directory):
        # Keycloak signs a person in under the lower-case name, and that is
        # the account a resync makes too (ad_detector.provision).
        directory.people["Frank"] = _person("Frank")
        verdict = lookup.ask("frank")
        assert verdict.found and verdict.username == "frank"
        assert lookup.ask("Frank").status == lookup.SPELLING

    def test_an_api_that_matches_by_a_part_of_a_name_finds_nobody_by_it(self, directory):
        directory.exact = False
        assert lookup.ask("ali").status == lookup.UNKNOWN
        assert lookup.ask("alice").found

    def test_the_roles_are_the_sites_lists(self, directory, env):
        env.setenv("KEYCLOAK_USER_ROLES", "read,user-parent")
        env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        # Still holding the old role while being renamed: a subsidiary's.
        assert lookup.ask("dave").affiliation == "subsidiary"
        env.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        assert lookup.ask("alice").status == lookup.NO_ROLE

    def test_an_admin_role_alone_lets_a_person_in_as_on_the_web(self, directory):
        directory.people["carol"]["roles"] = _roles("admin")
        verdict = lookup.ask("carol")
        assert verdict.found and verdict.affiliation == ""

    def test_the_leavers_unit_is_nobodys_department(self, directory, env):
        env.setenv("AD_DETECTOR_LEAVER_ORG_CODES", "rd-7")
        verdict = lookup.ask("alice")
        assert verdict.found and verdict.org_code == ""

    def test_only_a_role_of_the_gateways_client_counts(self, directory):
        directory.people["carol"]["roles"] = _roles("read", "admin", client="another-application")
        assert lookup.ask("carol").status == lookup.NO_ROLE

    def test_it_is_two_calls_as_the_modules_own_client(self, directory):
        lookup.ask("alice")
        assert directory.requests == ["/realms/company/protocol/openid-connect/token", "/directory/v1/users"]
        sign_in, asked = directory.seen
        assert parse_qs(sign_in.content.decode())["client_id"] == [MODULE_CLIENT]
        assert asked.method == "GET" and asked.url.params["username"] == "alice"
        assert asked.headers["authorization"] == "Bearer module-token"

    def test_a_person_outside_what_the_client_is_shown_gets_no_account(self, directory):
        directory.people["alice"]["in_scope"] = False
        assert lookup.ask("alice").status == lookup.NO_ROLE

    def test_a_missing_list_of_roles_is_not_read_as_no_role_nor_as_one(self, directory):
        del directory.people["alice"]["roles"]
        with pytest.raises(lookup.LookupFailed, match="roles"):
            lookup.ask("alice")

    def test_two_people_of_one_name_are_not_an_answer(self, directory):
        directory.extra.append(_person("Alice", guid="guid-another"))
        with pytest.raises(lookup.LookupFailed, match="more than one"):
            lookup.ask("alice")

    @pytest.mark.parametrize("body", [{"count": 3}, "nothing", {"users": "alice"}])
    def test_an_answer_without_a_list_of_people_is_not_relied_on(self, directory, body):
        directory.body = body
        with pytest.raises(lookup.LookupFailed, match="no list of people"):
            lookup.ask("alice")

    @pytest.mark.parametrize("suffix, status, says", [
        ("/protocol/openid-connect/token", 401, "sign-in"),
        ("/users", 401, "HTTP 401"),
        ("/users", 403, "HTTP 403"),
        ("/users", 429, "too often"),
        ("/users", 500, "HTTP 500"),
    ])
    def test_a_refusal_names_the_status_and_never_the_body_or_the_secret(self, directory, suffix, status, says):
        directory.status[suffix] = status
        with pytest.raises(lookup.LookupFailed) as failed:
            lookup.ask("alice")
        text = str(failed.value)
        assert says in text and "top-secret" not in text and "s3cret" not in text

    def test_a_timeout_is_told_by_its_type(self, directory):
        directory.raises = httpx.ReadTimeout("")
        with pytest.raises(lookup.LookupFailed, match="ReadTimeout"):
            lookup.ask("alice")

    def test_a_person_without_the_enabled_field_is_not_relied_on(self, directory):
        del directory.people["alice"]["enabled"]
        with pytest.raises(lookup.LookupFailed, match="enabled"):
            lookup.ask("alice")

    def test_it_only_reads(self, directory):
        lookup.ask("alice")
        src = inspect.getsource(lookup)
        assert ".put(" not in src and ".delete(" not in src and ".patch(" not in src
        # The one POST is the module's client's own sign-in (ad_detector.api_sign_in).
        assert ".post(" not in src and '"POST"' not in src
        assert [request.method for request in directory.seen] == ["POST", "GET"]


# ── On the request path ──

class TestTheAccountIsMade:
    def test_the_request_is_served_and_billed_to_the_new_account(self, client, db_session, chat_app, directory):
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 200 and len(calls) == 1
        alice = _account("alice")
        assert alice is not None and not alice.is_service_account
        assert (alice.display_name, alice.org_code, alice.affiliation) == ("Alice Chen", "RD-7", "parent")
        with Session(_test_engine) as s:
            [row] = s.exec(select(UsageLog)).all()
        assert (row.user_id, row.via_user_id) == (alice.id, chat_app.id)

    def test_it_gets_what_a_first_sign_in_gives_and_nothing_more(self, client, chat_app, directory):
        _chat(client, _for("alice"))
        alice = _account("alice")
        # The default daily limit, no cloud access, not waived: the person's
        # own switches decide, and nobody set any.
        from app.core.config import get_default_daily_limit
        assert alice.daily_limit_usd == get_default_daily_limit()
        assert (alice.can_use_azure, alice.can_use_bedrock, alice.concurrency_waived) == (False, False, False)

    def test_the_detector_is_asked_once_for_a_person(self, client, chat_app, directory):
        _chat(client, _for("alice"))
        asked = len(directory.requests)
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 200 and len(directory.requests) == asked

    def test_it_is_in_the_audit_log_under_the_service_account(self, client, chat_app, directory):
        _chat(client, _for("alice"))
        _chat(client, _for("alice"))
        [row] = _audit()
        alice = _account("alice")
        assert (row.actor, row.method, row.route, row.status) == ("chat-app", "API", "on-behalf:account-created", 201)
        assert row.path == f"/admin/users/{alice.id}" and '"target": "alice"' in row.detail
        assert "affiliation" in row.detail

    def test_the_person_then_signs_in_to_that_account(self, client, db_session, chat_app, directory):
        _chat(client, _for("alice"))
        from app.core import auth

        with Session(_test_engine) as s:
            same = auth._sync_user(s, "alice", "Alice Chen", "RD-7", affiliation="parent")
        assert same.id == _account("alice").id

    def test_a_subsidiarys_person_is_recorded_as_one(self, client, chat_app, directory, env):
        env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "user-subsidiary")
        resp, _ = _chat(client, _for("dave"))
        assert resp.status_code == 200 and _account("dave").affiliation == "subsidiary"

    def test_a_person_with_an_account_is_never_asked_about(self, client, db_session, chat_app, directory):
        db_session.add(User(username="zoe", api_key="sk-zoe"))
        db_session.commit()
        resp, _ = _chat(client, _for("zoe"))
        assert resp.status_code == 200 and directory.requests == []

    def test_a_disabled_account_stays_refused_whatever_the_directory_says(self, client, db_session, chat_app, directory):
        db_session.add(User(username="alice", api_key="sk-alice", is_disabled=True))
        db_session.commit()
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "disabled" in resp.json()["detail"] and directory.requests == []

    def test_two_first_requests_at_once_make_one_account(self, client, db_session, chat_app, directory):
        # The second finds the row the first made while the detector answered.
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
    def test_nobody_is_provisioned_and_the_application_is_not_told_which_it_was(self, client, chat_app, directory, name):
        resp, calls = _chat(client, _for(name))
        assert resp.status_code == 403 and calls == []
        detail = resp.json()["detail"]
        assert "does not list that name" in detail
        # Not whether the directory knows the name, has it disabled or how it is spelt.
        assert "disabled" not in detail and "'alice'" not in detail
        assert _account(name) is None and _account(name.lower()) is None and _audit() == []

    def test_the_log_says_which(self, client, chat_app, directory):
        from app.core import deps

        with patch.object(deps.logger, "warning") as warning:
            _chat(client, _for("bob"))
        assert any("disabled in the directory" in str(c.args) for c in warning.call_args_list)

    def test_a_service_account_here_is_still_no_person(self, client, db_session, chat_app, directory):
        # A name that is a service account here never reaches the lookup.
        db_session.add(User(username="alice", api_key="sk-svc", is_service_account=True))
        db_session.commit()
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 403 and "service account" in resp.json()["detail"] and directory.requests == []

    def test_only_a_service_account_that_acts_for_users_can_cause_a_lookup(self, client, db_session, chat_app, directory, test_user):
        # A person's key is served as that person, header or not.
        resp, _ = _chat(client, _for("alice", key=test_user.api_key))
        assert resp.status_code == 200 and directory.requests == [] and _account("alice") is None

    def test_an_account_endpoint_never_looks_anybody_up(self, client, chat_app, directory):
        resp = client.get("/v1/me", headers=_for("alice"))
        assert resp.status_code == 403 and directory.requests == [] and _account("alice") is None


class TestTheDetectorCannotBeAsked:
    def test_it_is_a_503_to_retry_and_never_an_account(self, client, chat_app, directory):
        directory.raises = httpx.ConnectError("no route to directory.test")
        resp, calls = _chat(client, _for("alice"))
        assert resp.status_code == 503 and calls == []
        assert resp.headers["retry-after"] == str(int(lookup.BREAKER_S))
        # Nothing of where the detector is, or why.
        assert "directory.test" not in resp.text and "ConnectError" not in resp.text
        assert _account("alice") is None and _audit() == []

    def test_after_a_failure_the_detector_is_left_alone_for_a_while(self, client, chat_app, directory):
        directory.raises = httpx.ReadTimeout("")
        _chat(client, _for("alice"))
        asked = len(directory.requests)
        directory.raises = None
        resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 503 and len(directory.requests) == asked
        with patch.object(lookup.time, "monotonic", return_value=lookup.time.monotonic() + lookup.BREAKER_S + 1):
            resp, _ = _chat(client, _for("alice"))
        assert resp.status_code == 200

    def test_people_with_an_account_are_served_while_the_detector_is_down(self, client, db_session, chat_app, directory):
        db_session.add(User(username="zoe", api_key="sk-zoe"))
        db_session.commit()
        directory.raises = httpx.ConnectError("down")
        resp, _ = _chat(client, _for("zoe"))
        assert resp.status_code == 200


class TestBounded:
    def test_a_no_is_remembered(self, directory):
        assert lookup.resolve("nobody").status == lookup.UNKNOWN
        asked = len(directory.requests)
        assert lookup.resolve("nobody").status == lookup.UNKNOWN
        assert len(directory.requests) == asked

    def test_and_asked_again_later(self, directory):
        lookup.resolve("carol")
        directory.people["carol"]["roles"] = _roles("read")
        assert lookup.resolve("carol").status == lookup.NO_ROLE
        with patch.object(lookup.time, "monotonic", return_value=lookup.time.monotonic() + lookup.NEGATIVE_TTL_S + 1):
            assert lookup.resolve("carol").found

    def test_a_yes_is_not_remembered_here(self, directory):
        # The account is what remembers it; a person disabled in the directory
        # before their account was made must not be let in from a cache.
        assert lookup.resolve("alice").found
        directory.people["alice"]["enabled"] = False
        assert lookup.resolve("alice").status == lookup.DISABLED

    def test_at_most_so_many_a_minute(self, directory):
        for i in range(lookup.MAX_PER_MINUTE):
            assert lookup.resolve(f"nobody-{i}").status == lookup.UNKNOWN
        asked = directory.asked_about_users()
        verdict = lookup.resolve("alice")
        assert verdict.status == lookup.UNAVAILABLE and directory.asked_about_users() == asked

    def test_at_most_so_many_at_once(self, directory):
        held = [lookup._slots.acquire(blocking=False) for _ in range(lookup.MAX_CONCURRENT)]
        try:
            assert all(held)
            assert lookup.resolve("alice").status == lookup.UNAVAILABLE and directory.requests == []
        finally:
            for _ in held:
                lookup._slots.release()
        assert lookup.resolve("alice").found

    def test_the_cache_cannot_grow_without_end(self, directory):
        with patch.object(lookup, "MAX_PER_MINUTE", 10**6), patch.object(lookup, "_CACHE_MAX", 50):
            for i in range(120):
                lookup.resolve(f"nobody-{i}")
            assert len(lookup._negative) <= 50

    def test_it_never_raises_into_the_request(self, directory):
        with patch.object(lookup, "ask", side_effect=RuntimeError("boom")):
            assert lookup.resolve("alice").status == lookup.UNAVAILABLE

    def test_no_connection_is_held_while_the_detector_answers(self):
        from app.core import deps

        src = inspect.getsource(deps._looked_up)
        assert src.index("session.close()") < src.index("on_behalf_lookup.resolve(")

    def test_the_service_knows_no_request_and_no_database(self):
        src = inspect.getsource(lookup)
        assert "Session" not in src and "fastapi" not in src and "engine" not in src
