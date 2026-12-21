"""API tokens (app/core/api_token.py): a short-lived Keycloak access token
taken where an API key is, on the model API.

What is pinned here: it is off unless switched on; the key comes first and
keeps every rule it had; the token is the gateway's own sign-in client's
(the one the web UI and the account endpoints take, no client of its own);
it names a person and their account is then judged as by its key (budget,
IP allowlist, bill); and a write another site's page sent is refused.

Tokens here are really signed (RS256) and really verified; only the HTTP
read of the realm's key set is replaced."""

from __future__ import annotations

import ast
import json
import re
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlmodel import Session, select

from app.core import api_token, auth, deps, keycloak
from app.models.schema import AuditLog, ClientViolation, UsageLog, User
from app.services import auth_throttle, ip_allowlist

from .conftest import auth_header, make_httpx_response, make_post_coro

# app.routers.* are imported inside the tests, never at module level.

# The suite replaces ``auth._decode_jwt`` with a stand-in; these tests put
# the real one back, so a token is checked as production checks it.
_REAL_DECODE = auth._decode_jwt

ISSUER = "https://sso.example.test/realms/company"
CLIENT = "llm_gateway"           # the gateway's sign-in client: the token is its own
OTHER_AUDIENCE = "app-a"   # another client of the realm (an application's)
OWN_KEY = "sk-testkey123"
OUTSIDE = "192.0.2.99"
CHAT = {"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]}
COMPLETION = {
    "id": "chatcmpl-1", "object": "chat.completion", "model": "real-llm-v1",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}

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
        "azp": CLIENT,
        "aud": "account",
        "sub": "f3b0c1de-0000-4000-8000-000000000001",
        "preferred_username": "testuser",
        "name": "Test User",
        "resource_access": {CLIENT: {"roles": ["read"]}},
    }
    claims.update(over)
    return {k: v for k, v in claims.items() if v is not None}


def _token(key=_REALM_KEY, **over) -> str:
    return pyjwt.encode(_claims(**over), key, algorithm="RS256", headers={"kid": "realm-1"})


def _bearer(token: str | None = None) -> dict:
    return {"Authorization": f"Bearer {token or _token()}"}


def _add(db_session: Session, **fields) -> User:
    user = User(**fields)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _account(db_session: Session, username: str) -> User | None:
    db_session.expire_all()
    return db_session.exec(select(User).where(User.username == username)).first()


def _served():
    return make_post_coro(make_httpx_response(200, COMPLETION))


@pytest.fixture
def realm(monkeypatch):
    """Keycloak as the sign-in and the realm's keys served; API tokens still off."""
    for name in ("KEYCLOAK_JWKS_URL", "KEYCLOAK_USERNAME_CLAIM", "KEYCLOAK_ORG_CLAIM", "KEYCLOAK_CA_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_CLIENT_ID", CLIENT)
    keycloak.reset_keys()
    with (
        patch.object(keycloak, "_fetch_jwks", return_value={"keys": [_JWK]}),
        patch("app.core.auth._decode_jwt", _REAL_DECODE),
    ):
        yield monkeypatch
    keycloak.reset_keys()


@pytest.fixture
def api_tokens(realm):
    """... and API tokens switched on."""
    realm.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
    return realm


@pytest.fixture
def small_throttle():
    with (
        patch.object(auth_throttle, "DISTINCT_KEYS", 3),
        patch.object(auth_throttle, "WINDOW_S", 600),
        patch.object(auth_throttle, "LOCKOUT_S", 900),
    ):
        yield


class TestOffUnlessSwitchedOn:
    def test_off_by_default_a_token_is_a_wrong_key(self, client, realm, test_user, small_throttle):
        """Nothing changes for a site that did not switch it on: on the
        model API a bearer value is an API key, the sign-in's token is not
        one, and it counts as a guess. It is still the account endpoints'
        sign-in."""
        assert api_token.unavailable_reason() == "API_KEYCLOAK_TOKEN_ENABLED is not on"
        assert client.get("/v1/me", headers=_bearer()).status_code == 200
        for n in range(3):
            token = _token(jti=f"t{n}")
            assert not api_token.addressed(token) and api_token.verify(token) is None
            resp = client.get("/v1/models", headers=_bearer(token))
            assert resp.status_code == 401 and resp.json()["detail"] == "Invalid API key."
        assert client.get("/v1/models", headers=auth_header()).status_code == 429

    @pytest.mark.parametrize("value", ["", "maybe", "enforce", "2"])
    def test_a_typo_never_turns_it_on(self, client, realm, test_user, value):
        realm.setenv("API_KEYCLOAK_TOKEN_ENABLED", value)
        assert not api_token.is_enabled()
        assert client.get("/v1/models", headers=_bearer()).status_code == 401

    def test_no_setting_names_the_provider(self, client, api_tokens, test_user):
        # Keycloak is the only sign-in: the switch and the realm are all it needs.
        api_tokens.delenv("SSO_PROVIDER", raising=False)
        assert api_token.unavailable_reason() is None
        assert client.get("/v1/models", headers=_bearer()).status_code == 200

    def test_not_without_the_realm(self, api_tokens):
        api_tokens.delenv("KEYCLOAK_ISSUER_URL")
        assert "KEYCLOAK_ISSUER_URL" in api_token.unavailable_reason()

    def test_one_switch_and_no_client_of_its_own(self, api_tokens):
        """The owner's decision: the gateway's one client, nothing to name."""
        assert api_token.settings() == {"enabled": True, "issuer": ISSUER, "client_id": CLIENT}
        api_tokens.setenv("KEYCLOAK_CLIENT_ID", "another-name")
        assert api_token.settings()["client_id"] == "another-name"

    def test_a_setting_that_cannot_work_is_said_at_startup_and_stops_nothing(self, api_tokens):
        with patch.object(api_token, "logger") as log:
            api_token.log_status()
        assert "accepted" in log.info.call_args.args[0] and not log.error.called
        api_tokens.delenv("KEYCLOAK_ISSUER_URL")
        with patch.object(api_token, "logger") as log:
            api_token.log_status()
        assert "none is accepted" in log.error.call_args.args[0]
        with patch.object(api_token, "settings", side_effect=RuntimeError("boom")), patch.object(api_token, "logger"):
            api_token.log_status()  # never raises

    def test_a_setting_of_an_earlier_name_is_said_and_not_read(self, realm):
        """The feature had other settings while it was built. A ``.env`` from
        then must not look as if it worked: the names are a warning line, the
        switch they meant stays off, and no list of clients narrows anything."""
        realm.setenv("API_TOKEN_ENABLED", "true")
        realm.setenv("API_TOKEN_ALLOWED_CLIENTS", "some-client")
        realm.setenv("API_KEYCLOAK_TOKEN_AUDIENCE", " ")   # empty: nothing to say
        assert api_token.unread_settings() == ["API_TOKEN_ALLOWED_CLIENTS", "API_TOKEN_ENABLED"]
        assert api_token.unavailable_reason() == "API_KEYCLOAK_TOKEN_ENABLED is not on"
        with patch.object(api_token, "logger") as log:
            api_token.log_status()
        said = log.warning.call_args
        assert "not read" in said.args[0] and "API_TOKEN_ENABLED" in said.args[1]
        assert said.args[2] == "API_KEYCLOAK_TOKEN_ENABLED"

    def test_the_one_setting_is_not_reported_as_unread(self, api_tokens):
        assert api_token.unread_settings() == []
        with patch.object(api_token, "logger") as log:
            api_token.log_status()
        assert not log.warning.called


def _authenticate(token: str | None = None, key: str | None = None) -> User:
    from fastapi.security import HTTPAuthorizationCredentials

    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token) if token else None
    return deps._authenticate(credentials, key, check_daily_limit=True)


class TestTheModelApi:
    @pytest.mark.parametrize("path", ["/v1/models", "/models", "/azure/v1/models", "/aws/v1/models"])
    def test_a_token_opens_it(self, client, api_tokens, test_user, path):
        assert client.get(path, headers=_bearer()).status_code == 200

    def test_the_request_is_the_persons_own_and_billed_to_them(self, client, api_tokens, db_session, test_user):
        with patch.object(client.__httpx_mock__, "post", side_effect=_served()):
            resp = client.post("/v1/chat/completions", headers=_bearer(), json=CHAT)
        assert resp.status_code == 200 and resp.json()["choices"][0]["message"]["content"] == "Hello!"
        rows = db_session.exec(select(UsageLog)).all()
        assert [(r.user_id, r.via_user_id, r.input_tokens, r.output_tokens) for r in rows] == [(test_user.id, 0, 10, 5)]

    def test_in_either_header_as_a_key(self, client, api_tokens, test_user):
        """Anthropic's clients send their credential as ``x-api-key``."""
        assert client.get("/v1/models", headers={"x-api-key": _token()}).status_code == 200

    def test_the_messages_route_too(self, client, api_tokens, test_user):
        resp = client.post("/v1/messages/count_tokens", headers={"x-api-key": _token()}, json=CHAT)
        assert resp.status_code == 200

    def test_the_key_still_works_and_comes_first(self, client, api_tokens, db_session, test_user):
        assert client.get("/v1/models", headers=auth_header()).status_code == 200
        # A valid key beside a token that is dead, or somebody else's: the key decides.
        _add(db_session, username="alice", api_key="sk-alice")
        with patch.object(api_token, "verify", wraps=api_token.verify) as verify:
            for token in (_token(exp=int(time.time()) - 60), _token(preferred_username="alice")):
                assert _authenticate(token, OWN_KEY).username == "testuser"
        assert not verify.called

    def test_a_key_that_looks_like_the_gateways_token_is_still_a_key(self, client, api_tokens, db_session, test_user):
        """Auth is an exact lookup: a key is never refused, or taken for
        something else, by its shape."""
        odd = _token(key=_OTHER_KEY, preferred_username="nobody")
        _add(db_session, username="oldtimer", api_key=odd)
        assert api_token.addressed(odd) and _authenticate(odd).username == "oldtimer"
        assert client.get("/v1/models", headers=_bearer(odd)).status_code == 200

    def test_the_daily_limit_is_the_accounts(self, client, api_tokens, db_session, test_user):
        test_user.daily_limit_usd = 0.0
        db_session.add(test_user)
        db_session.commit()
        resp = client.post("/v1/chat/completions", headers=_bearer(), json=CHAT)
        assert resp.status_code == 429 and "Retry-After" in resp.headers
        # ... and the account endpoints still answer, which is when a client asks.
        assert client.get("/v1/me", headers=_bearer()).status_code == 200

    def test_cloud_access_is_the_accounts(self, client, api_tokens, db_session, test_user):
        test_user.can_use_azure = False
        db_session.add(test_user)
        db_session.commit()
        assert client.get("/azure/v1/models", headers=_bearer()).status_code == 403

    def test_a_disabled_account_is_refused_whatever_the_token_says(self, client, api_tokens, db_session, test_user):
        """As by its key: on the model API an admin's token is no exception."""
        test_user.is_disabled = True
        db_session.add(test_user)
        db_session.commit()
        admin = _token(resource_access={CLIENT: {"roles": ["admin"]}})
        for token in (_token(), admin):
            assert client.get("/v1/models", headers=_bearer(token)).status_code == 403

    def test_a_token_grants_no_admin_right(self, client, api_tokens, db_session, test_user):
        test_user.is_admin = True  # the retired column
        db_session.add(test_user)
        db_session.commit()
        user = _authenticate(_token(resource_access={CLIENT: {"roles": ["admin"]}}))
        assert user.username == "testuser" and user.is_admin is False

    def test_a_first_request_makes_the_account_as_a_first_sign_in_does(self, client, api_tokens, db_session, test_user):
        assert _account(db_session, "newcomer") is None
        token = _token(preferred_username="newcomer", name="New Comer", org_code="RD-7")
        assert client.get("/v1/models", headers=_bearer(token)).status_code == 200
        made = _account(db_session, "newcomer")
        assert (made.display_name, made.org_code, made.is_service_account) == ("New Comer", "RD-7", False)

    def test_nobody_is_a_service_account_by_token(self, client, api_tokens, db_session, test_user):
        _add(db_session, username="hr-chat", api_key="sk-hr-chat-secret", is_service_account=True, acts_for_users=True)
        resp = client.get("/v1/models", headers=_bearer(_token(preferred_username="hr-chat")))
        assert resp.status_code == 403 and "sk-hr-chat-secret" not in resp.text

    def test_a_persons_token_acts_for_nobody(self, client, api_tokens, db_session, test_user):
        """``X-On-Behalf-Of`` is a service account's key's, and a token is a person's."""
        _add(db_session, username="alice", api_key="sk-alice")
        with patch.object(client.__httpx_mock__, "post", side_effect=_served()):
            client.post("/v1/chat/completions", headers={**_bearer(), "X-On-Behalf-Of": "alice"}, json=CHAT)
        assert [r.user_id for r in db_session.exec(select(UsageLog)).all()] == [test_user.id]


class TestWhichToken:
    """The gateway's own sign-in client's, by the web UI's own check."""

    def test_it_is_the_token_the_sign_in_takes(self, client, api_tokens, db_session, test_user):
        """No client of its own: what opens the dashboard's data, and what
        ``POST /auth/api-key`` gives the key for, is what the model API
        takes. So it opens nothing its holder could not reach already."""
        token = _token()
        assert auth._decode_jwt(token) == api_token.verify(token)
        assert client.get("/v1/models", headers=_bearer(token)).status_code == 200
        assert client.get("/v1/me", headers=_bearer(token)).json()["username"] == "testuser"
        assert client.post("/auth/api-key", headers=_bearer(token)).json()["api_key"] == OWN_KEY

    @pytest.mark.parametrize("over", [
        {"exp": int(time.time()) - 60},
        {"iss": "https://elsewhere.example.test/realms/company"},
        {"typ": "ID"},
        {"preferred_username": None},
    ])
    def test_what_is_refused(self, client, api_tokens, test_user, over):
        resp = client.get("/v1/models", headers=_bearer(_token(**over)))
        assert resp.status_code == 401 and "access token" in resp.json()["detail"]

    def test_signed_by_someone_else(self, client, api_tokens, test_user):
        assert client.get("/v1/models", headers=_bearer(_token(key=_OTHER_KEY))).status_code == 401

    def test_issued_for_the_gateways_client_by_azp_or_by_aud(self, client, api_tokens, test_user):
        """The web sign-in's rule (``keycloak._issued_for``), not a new one."""
        named = _token(azp="some-tool", aud=["account", CLIENT])
        assert client.get("/v1/models", headers=_bearer(named)).status_code == 200

    def test_a_token_of_another_client_is_none(self, client, api_tokens, test_user):
        """The MCP gateway's token, or any other client's of the realm: not
        issued for the gateway's client, so it is a wrong key here."""
        other = _token(azp="llm_gateway_tools", aud=OTHER_AUDIENCE)
        assert not api_token.addressed(other)
        resp = client.get("/v1/models", headers=_bearer(other))
        assert resp.status_code == 401 and resp.json()["detail"] == "Invalid API key."

    def test_who_may_use_it_is_who_may_use_the_dashboard(self, client, api_tokens, db_session, test_user):
        """The gateway's own read role, read from the token, before any
        account is made: sending a token is no way round it."""
        for roles in ({"app-a": {"roles": ["read"]}}, {CLIENT: {"roles": ["something"]}}, {}, None):
            token = _token(preferred_username="newcomer", resource_access=roles)
            resp = client.get("/v1/models", headers=_bearer(token))
            assert resp.status_code == 403 and "read" in resp.json()["detail"], roles
        assert _account(db_session, "newcomer") is None
        admin = _token(resource_access={CLIENT: {"roles": ["admin"]}})
        assert client.get("/v1/models", headers=_bearer(admin)).status_code == 200

    def test_what_a_value_says_it_is_lets_nobody_in(self, api_tokens):
        """``addressed`` reads without verifying: it only picks the check."""
        forged = _token(key=_OTHER_KEY)
        assert api_token.addressed(forged) and api_token.verify(forged) is None
        for value in ("sk-testkey123", "a.b.c", "", "...", _token(azp="x", aud="account"), _token(azp=None, aud=None)):
            assert not api_token.addressed(value), value


class TestCrossSite:
    """The token is what a browser's session becomes at the proxy, so a
    write by token is refused when another site's page sent it."""

    CROSS = [
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
    ]

    @pytest.mark.parametrize("extra", CROSS)
    def test_another_sites_page_cannot_spend_the_budget(self, client, api_tokens, db_session, test_user, extra):
        with patch.object(client.__httpx_mock__, "post", side_effect=_served()) as post:
            resp = client.post("/v1/chat/completions", headers={**_bearer(), **extra}, json=CHAT)
        assert resp.status_code == 403 and resp.json()["detail"] == "Cross-site request refused."
        assert not post.called and db_session.exec(select(UsageLog)).all() == []

    @pytest.mark.parametrize("extra", [{}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}])
    def test_a_program_and_the_gateways_own_page_are_served(self, client, api_tokens, test_user, extra):
        with patch.object(client.__httpx_mock__, "post", side_effect=_served()):
            resp = client.post("/v1/chat/completions", headers={**_bearer(), **extra}, json=CHAT)
        assert resp.status_code == 200

    @pytest.mark.parametrize("extra", CROSS)
    def test_a_key_is_never_asked(self, client, api_tokens, test_user, extra):
        """Nothing ambient carries a key: a browser application on another
        origin calls the API with its key, as before."""
        with patch.object(client.__httpx_mock__, "post", side_effect=_served()):
            resp = client.post("/v1/chat/completions", headers={**auth_header(), **extra}, json=CHAT)
        assert resp.status_code == 200

    def test_nobody_is_provisioned_by_a_refused_request(self, client, api_tokens, db_session, test_user):
        token = _token(preferred_username="newcomer")
        resp = client.post("/v1/chat/completions", headers={**_bearer(token), "Sec-Fetch-Site": "cross-site"}, json=CHAT)
        assert resp.status_code == 403 and _account(db_session, "newcomer") is None


class TestTheKeysRules:
    """The account a token names is judged as by its key."""

    @pytest.fixture()
    def client_at(self, db_session, test_user):
        from fastapi.testclient import TestClient

        from app.core.database import get_session
        from tests.conftest import _build_test_app

        app = _build_test_app()

        def _override_session():
            yield db_session

        app.dependency_overrides[get_session] = _override_session
        with ExitStack() as stack:
            def make(ip: str):
                return stack.enter_context(TestClient(app, raise_server_exceptions=False, client=(ip, 50000)))
            yield make

    def test_the_ip_allowlist_applies(self, client_at, api_tokens, db_session):
        """A token must be no way round the list: on the model API it opens
        what the key opens, from where the key opens it."""
        ip_allowlist.add_rule(db_session, "10.0.0.0/8", created_by="admin")
        ip_allowlist.refresh()
        with patch("app.services.ip_allowlist.get_ip_allowlist_settings", return_value={"mode": "enforce"}):
            assert client_at(OUTSIDE).get("/v1/models", headers=_bearer()).status_code == 403
            assert client_at("10.1.2.3").get("/v1/models", headers=_bearer()).status_code == 200

    def test_dead_tokens_never_lock_an_address(self, client, api_tokens, test_user, small_throttle):
        """A client whose token ran out sends the dead one on every request,
        and an office shares one address."""
        for n in range(10):
            dead = _token(exp=int(time.time()) - 60, jti=f"t{n}")
            assert client.get("/v1/models", headers=_bearer(dead)).status_code == 401
        assert client.get("/v1/models", headers=auth_header()).status_code == 200

    def test_a_wrong_key_beside_a_dead_token_is_counted_as_a_key(self, client, api_tokens, test_user, small_throttle):
        for n in range(3):
            headers = {**_bearer(_token(exp=int(time.time()) - 60)), "x-api-key": f"sk-guess-{n}"}
            assert client.get("/v1/models", headers=headers).status_code == 401
        assert client.get("/v1/models", headers=auth_header()).status_code == 429

    def test_a_token_for_someone_else_is_still_counted(self, client, api_tokens, test_user, small_throttle):
        """Only a value that names the gateway's client is spared the count."""
        for n in range(3):
            other = _token(azp="llm_gateway_tools", aud=OTHER_AUDIENCE, jti=f"t{n}")
            assert client.get("/v1/models", headers=_bearer(other)).json()["detail"] == "Invalid API key."
        assert client.get("/v1/models", headers=auth_header()).status_code == 429

    def test_a_locked_address_is_locked_for_a_token_too(self, client, api_tokens, test_user, small_throttle):
        for n in range(3):
            client.get("/v1/models", headers=auth_header(f"sk-guess-{n}"))
        with patch.object(api_token, "verify", wraps=api_token.verify) as verify:
            assert client.get("/v1/models", headers=_bearer()).status_code == 429
        assert not verify.called

    def test_the_keys_last_use_is_not_stamped(self, client, api_tokens, db_session, test_user):
        """The unused-key check must still see a key nobody sends."""
        deps._key_use_last.clear()
        with patch.object(deps, "_record_key_use") as record:
            assert client.get("/v1/models", headers=_bearer()).status_code == 200
            assert not record.called
            assert client.get("/v1/models", headers=auth_header()).status_code == 200
            assert record.called

    def test_no_connection_is_held_while_the_token_is_verified(self, client, api_tokens, test_user):
        """The realm's keys may be read over HTTP."""
        seen: list[bool] = []
        real = api_token.verify

        def verify(token, s=None):
            seen.append(any(in_transaction() for in_transaction in open_sessions))
            return real(token, s)

        open_sessions: list = []
        real_session = deps.Session

        class Watched(real_session):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                open_sessions.append(self.in_transaction)

        with patch.object(deps, "Session", Watched), patch.object(api_token, "verify", verify):
            assert client.get("/v1/models", headers=_bearer()).status_code == 200
        assert seen == [False]


class TestTheAccountEndpoints:
    """Nothing changes there: the same token was their sign-in already, and
    stays one, by the web UI's rules and with the sign-in's answer."""

    def test_the_token_is_the_sign_in_there_switched_on_or_off(self, client, realm, test_user):
        admin = _token(resource_access={CLIENT: {"roles": ["admin"]}})
        before = client.get("/v1/me", headers=_bearer(admin)).json()
        realm.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
        with patch.object(api_token, "verify", wraps=api_token.verify) as verify:
            after = client.get("/v1/me", headers=_bearer(admin)).json()
        assert before == after and after["is_admin"] is True and not verify.called

    def test_a_write_there_is_the_sign_ins(self, client, api_tokens, db_session, test_user):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db_session.add(ClientViolation(rule_id="CC001", username="testuser", first_seen_at=now, last_seen_at=now))
        db_session.commit()
        resp = client.post("/v1/notices/resolved", headers=_bearer())
        assert resp.status_code == 200 and resp.json()["resolved"] == ["CC001"]
        db_session.expire_all()
        rows = db_session.exec(select(AuditLog)).all()
        assert [(row.actor, json.loads(row.detail)["via"]) for row in rows] == [("testuser", "sso")]

    def test_only_as_a_bearer_there(self, client, api_tokens, test_user):
        """``x-api-key`` on an account endpoint holds a key, as before."""
        resp = client.get("/v1/me", headers={"x-api-key": _token()})
        assert resp.status_code == 401 and resp.json()["detail"] == "Invalid API key."


class TestNothingOfTheTokenIsKept:
    def test_never_in_a_log_line_or_an_answer(self, client, api_tokens, test_user):
        good, dead = _token(), _token(exp=int(time.time()) - 60)
        with patch.object(deps, "logger") as log, patch.object(api_token, "logger") as log2, \
                patch.object(keycloak, "logger") as log3:
            texts = [client.get("/v1/models", headers=_bearer(t)).text for t in (good, dead)]
        calls = log.method_calls + log2.method_calls + log3.method_calls
        lines = json.dumps([[str(a) for a in c.args] for c in calls])
        for token in (good, dead):
            assert token not in lines and all(token not in text for text in texts)


class TestWiring:
    def test_the_module_knows_no_request_no_account_and_no_service(self):
        """It says whether a token is one and whose; ``deps`` finds the
        account and applies the key's rules."""
        tree = ast.parse(Path(api_token.__file__).read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        ours = {name for name in imported if name.startswith("app")}
        assert ours == {"app.core", "app.core.auth", "app.core.keycloak", "app.core.logger", "app.core.logger.logger"}
        assert not {"fastapi", "sqlmodel", "starlette"} & {name.split(".")[0] for name in imported}

    def test_it_has_no_token_check_of_its_own(self):
        """One SSO token check (``auth._decode_jwt``): the module asks it,
        and verifies nothing itself."""
        source = Path(api_token.__file__).read_text()
        assert "auth._decode_jwt(" in source
        assert not re.search(r"keycloak\.(decode|decode_for|_verified_claims)\(", source)

    def test_one_place_checks_a_token_and_every_api_route_passes_it(self):
        """The token is judged inside ``_authenticate``, where the key is:
        no route has a token check of its own, so none can skip the IP
        allowlist or the daily limit for one."""
        from fastapi.routing import iter_route_contexts

        from tests.conftest import _build_test_app

        def calls(dependant) -> set:
            return {dependant.call} | {c for d in dependant.dependencies for c in calls(d)}

        checking = {
            path.as_posix() for path in Path("app").rglob("*.py")
            if re.search(r"\bapi_token\.(verify|addressed|sign_in_refusal)\(", path.read_text())
        }
        assert checking == {"app/core/deps.py"}
        by_key = 0
        for context in iter_route_contexts(_build_test_app().routes):
            if getattr(context, "dependant", None) is None:
                continue
            if context.path.startswith(("/v1/chat", "/v1/messages", "/azure/v1/", "/aws/v1/")):
                by_key += 1
                assert calls(context.dependant) & {deps.get_current_user, deps.get_account_user}, context.path
        assert by_key > 10
