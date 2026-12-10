"""The MCP gateway's preflight (app/services/mcp_preflight.py, run by
scripts/mcp_preflight.py): what it says of the settings, the realm, the
gateway's client, the Keycloak clients, the endpoint and a real token.

Tokens are really signed and really verified, as in ``test_mcp_gateway``;
what is replaced is every HTTP read (the realm's documents, the Admin API,
the gateway's public address) and Keycloak's token endpoint."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.core import keycloak
from app.models.schema import User
from app.services import mcp_gateway
from app.services import mcp_preflight as pf

from . import test_mcp_gateway as gw
from .test_mcp_gateway import AUDIENCE, TOOLS, ISSUER, SIGN_IN_CLIENT, _claims, _token

# The MCP tests' own environment (Keycloak as the sign-in, the endpoint on,
# the realm's keys served), under the name the tests here ask for.
mcp_env = gw.mcp_env

URL = "https://gateway.example.test/mcp"
METADATA = "https://gateway.example.test/.well-known/oauth-protected-resource/mcp"
SECRET = "s3cret-of-the-gateway"


def _by(checks, name):
    found = [c for c in checks if c.name == name]
    assert found, f"no check named {name!r} among {[c.name for c in checks]}"
    return found[0]


def _statuses(checks):
    return {c.name: c.status for c in checks}


def _text(checks) -> str:
    return "\n".join(f"{c.name} {c.detail} {c.fix}" for c in checks)


def _response(status: int, body=None, headers=None) -> httpx.Response:
    if body is None:
        return httpx.Response(status, headers=headers)
    return httpx.Response(status, json=body, headers=headers)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class TestSettings:
    def test_ready(self, mcp_env):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", TOOLS)
        mcp_env.setenv("MCP_PUBLIC_URL", URL)
        checks = pf.check_settings(mcp_gateway.settings(), "keycloak")
        assert {c.status for c in checks} == {pf.OK}
        assert _by(checks, "served").status == pf.OK

    def test_not_switched_on_yet_is_a_to_do_not_a_fault(self, mcp_env):
        mcp_env.setenv("MCP_GATEWAY_ENABLED", "")
        checks = pf.check_settings(mcp_gateway.settings(), "keycloak")
        assert _by(checks, "MCP_GATEWAY_ENABLED").status == pf.TODO
        assert pf.FAIL not in {c.status for c in checks}

    def test_authcenter_before_the_switch_is_a_to_do_and_once_switched_on_a_fault(self, mcp_env):
        mcp_env.setenv("MCP_GATEWAY_ENABLED", "")
        assert _by(pf.check_settings(mcp_gateway.settings(), "authcenter"), "SSO_PROVIDER").status == pf.TODO
        mcp_env.setenv("MCP_GATEWAY_ENABLED", "true")
        assert _by(pf.check_settings(mcp_gateway.settings(), "authcenter"), "SSO_PROVIDER").status == pf.FAIL

    def test_the_gateways_own_client_and_no_other(self, mcp_env):
        """One client for the gateway: the audience is the sign-in's client,
        whatever the retired setting says."""
        checks = pf.check_settings(mcp_gateway.settings(), "keycloak")
        own = _by(checks, "the gateway's client")
        assert own.status == pf.OK and SIGN_IN_CLIENT in own.detail
        assert "MCP_KEYCLOAK_CLIENT_ID" not in _statuses(checks)

    def test_the_retired_setting_is_pointed_out_and_changes_nothing(self, mcp_env):
        """A site set up for a client of its own (``gateway-mcp``) is told the
        setting is no longer read, and what to change at Keycloak; the
        endpoint is served as before."""
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_ID", "gateway-mcp")
        s = mcp_gateway.settings()
        checks = pf.check_settings(s, "keycloak")
        retired = _by(checks, "MCP_KEYCLOAK_CLIENT_ID")
        assert retired.status == pf.WARN and "no longer read" in retired.detail
        assert "Audience mapper" in retired.fix and SIGN_IN_CLIENT in retired.fix
        assert s["client_id"] == SIGN_IN_CLIENT
        assert _statuses(checks)["served"] == pf.OK

    def test_the_retired_setting_naming_the_same_client_is_not_mentioned(self, mcp_env):
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_ID", SIGN_IN_CLIENT)
        assert "MCP_KEYCLOAK_CLIENT_ID" not in _statuses(pf.check_settings(mcp_gateway.settings(), "keycloak"))

    def test_the_secret_under_its_earlier_name_is_pointed_out_and_not_used(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_CLIENT_SECRET", "")
        mcp_env.setenv("MCP_KEYCLOAK_CLIENT_SECRET", "s3cret-of-gateway-mcp")
        checks = pf.check_settings(mcp_gateway.settings(), "keycloak")
        assert _by(checks, "KEYCLOAK_CLIENT_SECRET").status == pf.TODO
        old = _by(checks, "MCP_KEYCLOAK_CLIENT_SECRET")
        assert old.status == pf.WARN and "no longer read" in old.detail and "KEYCLOAK_CLIENT_SECRET" in old.fix
        assert "s3cret-of-gateway-mcp" not in repr(checks)
        mcp_env.delenv("MCP_KEYCLOAK_CLIENT_SECRET")
        assert "MCP_KEYCLOAK_CLIENT_SECRET" not in _statuses(pf.check_settings(mcp_gateway.settings(), "keycloak"))

    def test_what_is_optional_is_said_not_failed(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_CLIENT_SECRET", "")
        checks = pf.check_settings(mcp_gateway.settings(), "keycloak")
        assert _by(checks, "KEYCLOAK_CLIENT_SECRET").status == pf.TODO
        assert _by(checks, "MCP_ALLOWED_CLIENTS").status == pf.WARN
        assert _by(checks, "MCP_PUBLIC_URL").status == pf.WARN
        assert pf.FAIL not in {c.status for c in checks}

    def test_a_plain_http_address_is_pointed_out(self, mcp_env):
        mcp_env.setenv("MCP_PUBLIC_URL", "http://gateway.example.test/mcp")
        assert _by(pf.check_settings(mcp_gateway.settings(), "keycloak"), "MCP_PUBLIC_URL").status == pf.WARN

    def test_it_agrees_with_the_gateway_on_whether_it_is_served(self, mcp_env):
        """The preflight asks the gateway's own function, so the two cannot
        say different things about the same settings."""
        for name, value in (("MCP_GATEWAY_ENABLED", "maybe"), ("KEYCLOAK_ISSUER_URL", ""),
                            ("MCP_KEYCLOAK_CLIENT_ID", "gateway-mcp"), ("MCP_PUBLIC_URL", URL)):
            with pytest.MonkeyPatch.context() as mp:
                mp.setenv(name, value)
                s = mcp_gateway.settings()
                served = _statuses(pf.check_settings(s, "keycloak")).get("served") == pf.OK
                assert served == (mcp_gateway.unavailable_reason(s) is None), name


# ---------------------------------------------------------------------------
# The realm
# ---------------------------------------------------------------------------

_OIDC = {
    "issuer": ISSUER,
    "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
    "code_challenge_methods_supported": ["plain", "S256"],
    "grant_types_supported": ["authorization_code", "refresh_token", pf.TOKEN_EXCHANGE_GRANT],
}


def _realm(documents: dict):
    """``_get`` answering the given URLs and a 404 for every other."""
    def get(url, ca_file):
        if url in documents:
            return _response(200, documents[url])
        return _response(404, {"error": "not found"})
    return patch.object(pf, "_get", side_effect=get)


class TestRealm:
    AFTER = f"{ISSUER}/.well-known/openid-configuration"
    RFC8414 = "https://sso.example.test/.well-known/oauth-authorization-server/realms/company"

    def test_the_addresses_a_client_tries(self):
        assert [url for _, url in pf.metadata_addresses(ISSUER)] == [
            self.RFC8414,
            "https://sso.example.test/.well-known/openid-configuration/realms/company",
            self.AFTER,
        ]

    def test_everything_a_client_and_the_exchange_need(self, mcp_env):
        with _realm({self.AFTER: _OIDC, self.RFC8414: _OIDC}):
            checks = pf.check_realm(mcp_gateway.settings())
        assert {c.status for c in checks} == {pf.OK}
        assert {c.name for c in checks} == {"authorization server metadata", "PKCE", "token exchange"}

    def test_only_the_openid_address_is_said(self, mcp_env):
        with _realm({self.AFTER: _OIDC}):
            checks = pf.check_realm(mcp_gateway.settings())
        found = _by(checks, "authorization server metadata")
        assert found.status == pf.WARN and "authServerMetadataUrl" in found.fix

    def test_a_realm_that_does_not_offer_the_exchange_is_a_warning(self, mcp_env):
        """The published list is a hint; the exchange checks are the proof."""
        doc = {**_OIDC, "grant_types_supported": ["authorization_code"]}
        with _realm({self.AFTER: doc, self.RFC8414: doc}):
            assert _by(pf.check_realm(mcp_gateway.settings()), "token exchange").status == pf.WARN

    def test_no_pkce_is_a_fault(self, mcp_env):
        doc = {**_OIDC, "code_challenge_methods_supported": ["plain"]}
        with _realm({self.AFTER: doc, self.RFC8414: doc}):
            assert _by(pf.check_realm(mcp_gateway.settings()), "PKCE").status == pf.FAIL

    def test_an_internal_token_address_is_pointed_out(self, mcp_env):
        mcp_env.setenv("MCP_KEYCLOAK_TOKEN_URL", "http://keycloak.internal:8080/realms/company/protocol/openid-connect/token")
        with _realm({self.AFTER: _OIDC, self.RFC8414: _OIDC}):
            assert _by(pf.check_realm(mcp_gateway.settings()), "token endpoint address").status == pf.WARN

    def test_nothing_answering_is_one_fault(self, mcp_env):
        with patch.object(pf, "_get", side_effect=httpx.ConnectError("refused")):
            checks = pf.check_realm(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL]


# ---------------------------------------------------------------------------
# The gateway's client and its secret
# ---------------------------------------------------------------------------

def _keycloak_says(status: int, body: dict | None = None):
    return patch.object(mcp_gateway, "_post_token", return_value=_response(status, body or {}))


class TestSecret:
    def test_no_secret_is_not_checked(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_CLIENT_SECRET", "")
        with patch.object(mcp_gateway, "_post_token") as post:
            checks = pf.check_secret(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.SKIP]
        post.assert_not_called()

    def test_a_refused_made_up_token_means_the_client_was_accepted(self, mcp_env):
        with _keycloak_says(400, {"error": "invalid_request", "error_description": "Invalid token"}) as post:
            checks = pf.check_secret(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.OK]
        sent = post.call_args.args[1]
        assert sent["subject_token"] == pf._MADE_UP_TOKEN and sent["audience"] == AUDIENCE

    def test_a_refused_client_is_the_secret(self, mcp_env):
        with _keycloak_says(401, {"error": "invalid_client", "error_description": "Invalid client or Invalid client credentials"}):
            checks = pf.check_secret(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL]
        assert "KEYCLOAK_CLIENT_SECRET" in checks[0].fix

    def test_token_exchange_not_enabled_is_pointed_out(self, mcp_env):
        with _keycloak_says(400, {"error": "unauthorized_client",
                                  "error_description": "Standard token exchange is not enabled for the requested client"}):
            checks = pf.check_secret(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.WARN]
        assert "Standard Token Exchange" in checks[0].fix

    def test_keycloak_not_reached(self, mcp_env):
        with patch.object(mcp_gateway, "_post_token", side_effect=httpx.ConnectTimeout("slow")):
            checks = pf.check_secret(mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL] and "ConnectTimeout" in checks[0].detail

    def test_the_secret_is_in_no_line(self, mcp_env):
        with _keycloak_says(401, {"error": "invalid_client", "error_description": f"bad secret {SECRET}"[:20]}):
            assert SECRET not in _text(pf.check_secret(mcp_gateway.settings()))


# ---------------------------------------------------------------------------
# The Keycloak clients
# ---------------------------------------------------------------------------

_AUDIENCE_CLIENT = {
    "clientId": AUDIENCE, "enabled": True, "publicClient": False,  # the gateway's own client
    "standardFlowEnabled": True, "implicitFlowEnabled": False,
    "directAccessGrantsEnabled": False, "serviceAccountsEnabled": False,
    "attributes": {"standard.token.exchange.enabled": "true"},
}
_TOOLS_CLIENT = {
    "clientId": TOOLS, "enabled": True, "publicClient": True,
    "standardFlowEnabled": True, "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
    "redirectUris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "attributes": {"pkce.code.challenge.method": "S256"},
    "fullScopeAllowed": False,
    "defaultClientScopes": ["basic", "mcp"],
}


class _Admin:
    """The Admin API's ``GET /clients``: by ``clientId``, or the first few."""

    def __init__(self, clients: list[dict], status: int = 200):
        self.clients, self.status = clients, status

    def get(self, url, params=None, headers=None):
        assert headers == {"Authorization": "Bearer checker"}
        if self.status != 200:
            return _response(self.status, {"error": "forbidden"})
        wanted = (params or {}).get("clientId")
        rows = [c for c in self.clients if c["clientId"] == wanted] if wanted else self.clients[:1]
        return _response(200, rows)


def _clients(clients, s, status=200):
    return pf.check_clients(_Admin(clients, status), "https://sso.example.test/admin/realms/company",
                            {"Authorization": "Bearer checker"}, s)


class TestClients:
    def test_as_the_design_wants_them(self, mcp_env):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", TOOLS)
        checks = _clients([_AUDIENCE_CLIENT, _TOOLS_CLIENT], mcp_gateway.settings())
        assert {c.status for c in checks} == {pf.OK}, _text([c for c in checks if c.status != pf.OK])

    def test_a_client_that_may_not_read_clients_is_a_skip(self, mcp_env):
        for checks in (_clients([], mcp_gateway.settings(), status=403), _clients([], mcp_gateway.settings())):
            assert [c.status for c in checks] == [pf.SKIP]
            assert "view-clients" in checks[0].fix

    def test_a_missing_client_is_a_fault(self, mcp_env):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", TOOLS)
        checks = _clients([_TOOLS_CLIENT], mcp_gateway.settings())
        assert _by(checks, f"client {AUDIENCE}").status == pf.FAIL
        assert _by(checks, f"client {TOOLS}").status == pf.OK

    def test_the_gateways_client(self):
        """It asks for the exchange, so it needs its secret; that it also
        signs people in (the browser flow) is what it is for, never a fault."""
        public = pf.check_gateway_client({**_AUDIENCE_CLIENT, "publicClient": True}, AUDIENCE)
        assert _by(public, f"client {AUDIENCE}").status == pf.FAIL
        disabled = pf.check_gateway_client({**_AUDIENCE_CLIENT, "enabled": False}, AUDIENCE)
        assert _by(disabled, f"client {AUDIENCE}").status == pf.FAIL
        signs_in = pf.check_gateway_client({**_AUDIENCE_CLIENT, "standardFlowEnabled": True}, AUDIENCE)
        assert {c.status for c in signs_in} == {pf.OK}

    def test_token_exchange_not_seen_is_a_warning_never_a_fault(self):
        """The attribute's name is Keycloak's own and may differ by version:
        not seeing it proves nothing, the exchange with a real token does."""
        checks = pf.check_gateway_client({**_AUDIENCE_CLIENT, "attributes": {}}, AUDIENCE)
        assert _by(checks, f"{AUDIENCE}: token exchange").status == pf.WARN

    def test_what_would_put_too_much_into_a_persons_token(self):
        checks = pf.check_sign_in_client(
            {**_TOOLS_CLIENT, "fullScopeAllowed": True, "defaultClientScopes": ["roles", "mcp"]}, TOOLS)
        assert _by(checks, f"{TOOLS}: full scope").status == pf.WARN
        scopes = _by(checks, f"{TOOLS}: default scopes")
        assert scopes.status == pf.WARN and "past the gateway" in scopes.fix

    def test_a_public_client_needs_pkce_and_a_loopback_address(self):
        checks = pf.check_sign_in_client({**_TOOLS_CLIENT, "attributes": {}, "redirectUris": ["https://x.test/cb"]}, TOOLS)
        assert _by(checks, f"{TOOLS}: PKCE").status == pf.WARN
        assert _by(checks, f"{TOOLS}: redirect URIs").status == pf.WARN

    def test_a_server_side_application_is_not_asked_for_them(self):
        checks = pf.check_sign_in_client(
            {**_TOOLS_CLIENT, "publicClient": False, "attributes": {}, "redirectUris": ["https://chat.test/cb"]}, "chat-web")
        assert {c.status for c in checks} == {pf.OK}

    def test_a_wildcard_redirect_and_the_older_flows(self):
        checks = pf.check_sign_in_client(
            {**_TOOLS_CLIENT, "redirectUris": ["*", "http://localhost/callback"], "directAccessGrantsEnabled": True}, TOOLS)
        assert _by(checks, f"{TOOLS}: redirect URI wildcard").status == pf.WARN
        assert _by(checks, f"{TOOLS}: other flows").status == pf.WARN

    def test_without_named_clients_they_are_not_known(self, mcp_env):
        checks = _clients([_AUDIENCE_CLIENT], mcp_gateway.settings())
        assert _by(checks, "the clients people sign in with").status == pf.SKIP


# ---------------------------------------------------------------------------
# The endpoint, without a credential
# ---------------------------------------------------------------------------

def _gateway(post: httpx.Response | Exception, get: httpx.Response | Exception | None = None):
    calls = []

    def probe(method, url, **kwargs):
        calls.append((method, url, kwargs))
        answer = post if method == "POST" else get
        if isinstance(answer, Exception):
            raise answer
        return answer
    return patch.object(pf, "_probe", side_effect=probe), calls


_CHALLENGE = {"www-authenticate": f'Bearer resource_metadata="{METADATA}"'}
_METADATA_DOC = {"resource": URL, "authorization_servers": [ISSUER], "bearer_methods_supported": ["header"]}


class TestEndpoint:
    def test_a_401_that_names_the_sign_in(self, mcp_env):
        patched, calls = _gateway(_response(401, {"detail": "Missing access token."}, _CHALLENGE),
                                  _response(200, _METADATA_DOC))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert {c.status for c in checks} == {pf.OK}
        assert [(m, u) for m, u, _ in calls] == [("POST", URL), ("GET", METADATA)]

    def test_no_credential_is_ever_sent(self, mcp_env):
        """A first authenticated use would create the person's account."""
        patched, calls = _gateway(_response(401, {}, _CHALLENGE), _response(200, _METADATA_DOC))
        with patched:
            pf.check_endpoint(URL, mcp_gateway.settings())
        for _, _, kwargs in calls:
            assert "headers" not in kwargs and "auth" not in kwargs
        source = Path(pf.__file__).read_text(encoding="utf-8")
        assert "Authorization" not in source

    def test_a_redirect_is_nginx_sending_it_to_the_web_sign_in(self, mcp_env):
        patched, _ = _gateway(_response(302, None, {"location": "https://gateway.example.test/oauth2/start?rd=/mcp"}))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL] and "location = /mcp" in checks[0].fix

    def test_a_404_is_a_gateway_that_does_not_serve_it(self, mcp_env):
        patched, _ = _gateway(_response(404, {"detail": "Not found."}))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL] and "MCP_GATEWAY_ENABLED" in checks[0].fix

    def test_a_401_without_the_header_is_a_proxy_that_dropped_it(self, mcp_env):
        patched, _ = _gateway(_response(401, {}))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert _by(checks, "where to sign in").status == pf.FAIL

    def test_metadata_for_another_address_is_a_fault(self, mcp_env):
        """A client refuses metadata whose resource is not what it connected to."""
        doc = {**_METADATA_DOC, "resource": "http://127.0.0.1:8000/mcp"}
        patched, _ = _gateway(_response(401, {}, _CHALLENGE), _response(200, doc))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        found = _by(checks, "sign-in metadata: resource")
        assert found.status == pf.FAIL and f"MCP_PUBLIC_URL={URL}" in found.fix

    def test_metadata_behind_the_web_sign_in_is_a_fault(self, mcp_env):
        patched, _ = _gateway(_response(401, {}, _CHALLENGE), _response(302, None, {"location": "/oauth2/start"}))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert _by(checks, "sign-in metadata").status == pf.FAIL

    def test_another_realm_than_this_shells_is_a_fault(self, mcp_env):
        doc = {**_METADATA_DOC, "authorization_servers": ["https://sso.example.test/realms/other"]}
        patched, _ = _gateway(_response(401, {}, _CHALLENGE), _response(200, doc))
        with patched:
            assert _by(pf.check_endpoint(URL, mcp_gateway.settings()), "sign-in metadata: realm").status == pf.FAIL

    def test_a_certificate_this_host_does_not_trust_is_a_skip(self, mcp_env):
        patched, _ = _gateway(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate"))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.SKIP]

    def test_not_reached_is_a_fault(self, mcp_env):
        patched, _ = _gateway(httpx.ConnectError("connection refused"))
        with patched:
            checks = pf.check_endpoint(URL, mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL]


# ---------------------------------------------------------------------------
# A real token
# ---------------------------------------------------------------------------

class TestToken:
    def test_a_token_as_the_design_wants_it(self, mcp_env, db_session):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", TOOLS)
        token = _token()
        checks, accepted = pf.check_token(token, mcp_gateway.settings(), db_session)
        assert {c.status for c in checks} == {pf.OK}, _text([c for c in checks if c.status != pf.OK])
        assert accepted == token
        assert _by(checks, "the gateway's own check").detail == "let in as alice"
        assert _by(checks, "aud").detail == f"{AUDIENCE} and nothing else"
        assert "first use creates it" in _by(checks, "the account here").detail

    def test_the_token_is_in_no_line(self, mcp_env, db_session):
        for token in (_token(), _token(aud=[AUDIENCE, "app-a"]), _token(aud="account"), _token(resource_access={})):
            checks, _ = pf.check_token(token, mcp_gateway.settings(), db_session)
            text = _text(checks)
            assert token not in text
            for part in token.split("."):
                assert part not in text

    def test_no_read_role_is_the_403_people_will_see(self, mcp_env):
        checks, accepted = pf.check_token(_token(resource_access={"app-a": {"roles": ["viewer"]}}), mcp_gateway.settings())
        assert _by(checks, "the gateway's read role").status == pf.FAIL
        own = _by(checks, "the gateway's own check")
        assert own.status == pf.FAIL and mcp_gateway.REFUSED_NO_READ in own.detail
        assert accepted == ""

    def test_the_read_role_is_whichever_the_site_lists(self, mcp_env):
        mcp_env.setenv("KEYCLOAK_USER_ROLES", "user-parent")
        checks, accepted = pf.check_token(_token(), mcp_gateway.settings())
        assert _by(checks, "the gateway's read role").status == pf.FAIL and accepted == ""
        roles = {SIGN_IN_CLIENT: {"roles": ["user-parent"]}}
        checks, accepted = pf.check_token(_token(resource_access=roles), mcp_gateway.settings())
        assert _by(checks, "the gateway's read role").status == pf.OK and accepted

    def test_an_admin_is_let_in(self, mcp_env):
        roles = {SIGN_IN_CLIENT: {"roles": ["admin"]}}
        checks, accepted = pf.check_token(_token(resource_access=roles), mcp_gateway.settings())
        assert _by(checks, "the gateway's read role").status == pf.OK and accepted

    def test_a_token_for_another_client_is_none(self, mcp_env):
        """Not in aud and not the azp: the mapper is missing, a 401."""
        checks, accepted = pf.check_token(_token(aud="account"), mcp_gateway.settings())
        assert _by(checks, "aud").status == pf.FAIL and "Audience mapper" in _by(checks, "aud").fix
        assert _by(checks, "the gateway's own check").status == pf.FAIL and accepted == ""

    def test_the_gateways_own_token_is_one(self, mcp_env):
        """The token the gateway's client was issued itself (the browser's
        sign-in): the client is its azp, whatever aud says."""
        checks, accepted = pf.check_token(_token(aud="account", azp=AUDIENCE), mcp_gateway.settings())
        assert _by(checks, "aud").status == pf.WARN  # it also names "account"
        assert _by(checks, "the gateway's own check").status == pf.OK and accepted
        checks, accepted = pf.check_token(_token(aud=None, azp=AUDIENCE), mcp_gateway.settings())
        assert _by(checks, "aud").status == pf.OK and "azp" in _by(checks, "aud").detail and accepted

    def test_applications_in_aud_are_pointed_out(self, mcp_env):
        checks, accepted = pf.check_token(_token(aud=[AUDIENCE, "app-a"]), mcp_gateway.settings())
        assert _by(checks, "aud").status == pf.WARN and accepted

    def test_a_client_the_gateway_does_not_accept(self, mcp_env):
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", "claude-desktop")
        checks, accepted = pf.check_token(_token(), mcp_gateway.settings())
        assert _by(checks, "azp").status == pf.FAIL
        assert mcp_gateway.REFUSED_CLIENT in _by(checks, "the gateway's own check").detail and accepted == ""

    def test_an_expired_token_is_said_as_that(self, mcp_env):
        import time
        now = int(time.time())
        checks, accepted = pf.check_token(_token(iat=now - 900, exp=now - 600), mcp_gateway.settings())
        assert _by(checks, "exp").status == pf.FAIL
        assert _by(checks, "the gateway's own check").status == pf.FAIL and accepted == ""

    def test_an_id_token_and_another_realms(self, mcp_env):
        checks, _ = pf.check_token(_token(typ="ID"), mcp_gateway.settings())
        assert _by(checks, "typ").status == pf.FAIL
        checks, _ = pf.check_token(_token(iss="https://sso.example.test/realms/other"), mcp_gateway.settings())
        assert _by(checks, "iss").status == pf.FAIL

    def test_a_long_lived_token_and_no_application_roles_are_warnings(self, mcp_env):
        import time
        now = int(time.time())
        checks, accepted = pf.check_token(
            _token(iat=now, exp=now + 3600, resource_access={SIGN_IN_CLIENT: {"roles": ["read"]}}), mcp_gateway.settings())
        assert _by(checks, "lifetime").status == pf.WARN
        assert _by(checks, "application roles").status == pf.WARN
        assert accepted

    def test_the_claims_as_json_are_read_and_never_passed(self, mcp_env):
        """A payload has no signature: what could not be checked is a skip,
        and nothing of it can be exchanged."""
        checks, accepted = pf.check_token(json.dumps(_claims()), mcp_gateway.settings())
        own = _by(checks, "the gateway's own check")
        assert own.status == pf.SKIP and "would let it in" in own.detail
        assert accepted == ""
        checks, _ = pf.check_token(json.dumps(_claims(resource_access={})), mcp_gateway.settings())
        assert mcp_gateway.REFUSED_NO_READ in _by(checks, "the gateway's own check").detail

    def test_neither_a_token_nor_json(self, mcp_env):
        checks, accepted = pf.check_token("hello", mcp_gateway.settings())
        assert [c.status for c in checks] == [pf.FAIL] and accepted == ""

    def test_the_account_here(self, mcp_env, db_session):
        db_session.add(User(username="alice", api_key="sk-test-alice-preflight", is_disabled=True))
        db_session.add(User(username="reporting", api_key="sk-test-reporting-preflight", is_service_account=True))
        db_session.commit()
        checks, _ = pf.check_token(_token(), mcp_gateway.settings(), db_session)
        assert _by(checks, "the account here").status == pf.FAIL and "disabled" in _by(checks, "the account here").detail
        checks, _ = pf.check_token(_token(preferred_username="reporting"), mcp_gateway.settings(), db_session)
        assert "service account" in _by(checks, "the account here").detail

    def test_a_database_that_cannot_be_read_is_a_skip(self, mcp_env):
        from sqlalchemy.exc import OperationalError

        class Broken:
            def exec(self, statement):
                raise OperationalError("select", {}, Exception("no such host"))

        checks, accepted = pf.check_token(_token(), mcp_gateway.settings(), Broken())
        assert _by(checks, "the account here").status == pf.SKIP and accepted

    @pytest.mark.parametrize("over", [
        {},
        {"aud": [AUDIENCE, "app-a"]},
        {"aud": "account", "azp": AUDIENCE},
        {"aud": "account"},
        {"resource_access": {}},
        {"resource_access": {SIGN_IN_CLIENT: {"roles": ["admin"]}}},
        {"azp": "someone-else"},
        {"typ": "ID"},
        {"preferred_username": None},
    ])
    def test_its_verdict_is_the_endpoints(self, mcp_env, client, over):
        """Whatever the preflight says of a token, ``POST /mcp`` says the
        same of it: both ask ``decode_for`` and ``sign_in_refusal``."""
        mcp_env.setenv("MCP_ALLOWED_CLIENTS", f"{TOOLS},claude-desktop")
        token = _token(**over)
        _, accepted = pf.check_token(token, mcp_gateway.settings())
        answer = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                             headers={"Authorization": f"Bearer {token}"})
        assert (answer.status_code == 200) == bool(accepted), (over, answer.status_code)


# ---------------------------------------------------------------------------
# The exchange
# ---------------------------------------------------------------------------

def _exchanged(**over):
    """Keycloak answering the exchange with a second token: issued to the
    gateway's client, for app-a alone, with the person's roles there."""
    token = _token(**{"azp": AUDIENCE, "aud": "app-a", "resource_access": {"app-a": {"roles": ["viewer"]}}, **over})
    return patch.object(mcp_gateway, "_post_token",
                        return_value=_response(200, {"access_token": token, "expires_in": 300})), token


class TestExchange:
    def test_a_token_the_application_accepts(self, mcp_env):
        patched, second = _exchanged()
        with patched as post:
            checks = pf.check_exchange(_token(), "app-a", mcp_gateway.settings(), "alice")
        assert {c.status for c in checks} == {pf.OK}, _text([c for c in checks if c.status != pf.OK])
        assert post.call_args.args[1]["audience"] == "app-a"
        assert second not in _text(checks) and SECRET not in _text(checks)

    def test_refused_with_keycloaks_two_fields_and_a_hint(self, mcp_env):
        with _keycloak_says(400, {"error": "invalid_request", "error_description": "Requested audience not available: app-b"}):
            checks = pf.check_exchange(_token(), "app-b", mcp_gateway.settings(), "alice")
        assert [c.status for c in checks] == [pf.FAIL]
        assert "Requested audience not available" in checks[0].detail and "holds no role" in checks[0].fix

    def test_what_is_wrong_in_the_second_token(self, mcp_env):
        patched, _ = _exchanged(aud=["app-a", "app-b"], resource_access={"app-b": {"roles": ["x"]}},
                                preferred_username="bob", azp="someone")
        with patched:
            checks = pf.check_exchange(_token(), "app-a", mcp_gateway.settings(), "alice")
        s = _statuses(checks)
        assert s["for app-a: aud"] == pf.WARN
        assert s["for app-a: azp"] == pf.WARN
        assert s["for app-a: the person"] == pf.FAIL
        assert s["for app-a: roles there"] == pf.WARN
        assert s["for app-a: other roles"] == pf.WARN

    def test_a_token_for_someone_else_is_a_fault(self, mcp_env):
        patched, _ = _exchanged(aud="app-z")
        with patched:
            checks = pf.check_exchange(_token(), "app-a", mcp_gateway.settings(), "alice")
        assert _by(checks, "for app-a: aud").status == pf.FAIL


# ---------------------------------------------------------------------------
# All of it
# ---------------------------------------------------------------------------

@pytest.fixture
def quiet(mcp_env, monkeypatch):
    """Every outside read answered as a healthy set-up would, and counted."""
    for name in ("OFFBOARDING_KEYCLOAK_URL", "OFFBOARDING_KEYCLOAK_CLIENT_ID", "OFFBOARDING_KEYCLOAK_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    posts = []

    def post_token(url, data, ca_file):
        posts.append(data)
        if data["subject_token"] == pf._MADE_UP_TOKEN:
            return _response(400, {"error": "invalid_request", "error_description": "Invalid token"})
        second = _token(azp=AUDIENCE, aud=data["audience"], resource_access={data["audience"]: {"roles": ["viewer"]}})
        return _response(200, {"access_token": second, "expires_in": 300})

    def probe(method, url, **kwargs):
        return _response(401, {}, _CHALLENGE) if method == "POST" else _response(200, _METADATA_DOC)

    with patch.object(pf, "_get", return_value=_response(200, _OIDC)), \
            patch.object(pf, "_probe", side_effect=probe), \
            patch.object(mcp_gateway, "_post_token", side_effect=post_token):
        yield posts


class TestRun:
    def test_without_a_token_nothing_fails_and_what_was_not_checked_is_a_skip(self, quiet):
        checks = pf.run(None, url=URL)
        statuses = {c.status for c in checks}
        assert pf.FAIL not in statuses
        assert _by(checks, "Keycloak's clients").status == pf.SKIP
        assert _by(checks, "a real access token").status == pf.SKIP
        assert len(quiet) == 1   # the secret check alone asked Keycloak

    def test_no_address_is_a_skip(self, quiet):
        assert _by(pf.run(None), "the address people configure").status == pf.SKIP

    def test_the_whole_way_with_a_token_and_two_applications(self, quiet, db_session):
        checks = pf.run(db_session, token_text=_token(), applications=["app-a", "app-c"], url=URL)
        assert pf.FAIL not in {c.status for c in checks}, _text([c for c in checks if c.status == pf.FAIL])
        assert _by(checks, "for app-a").status == pf.OK and _by(checks, "for app-c").status == pf.OK
        assert [d["audience"] for d in quiet] == [AUDIENCE, "app-a", "app-c"]

    def test_a_token_the_gateway_refuses_is_never_taken_to_keycloak(self, quiet):
        checks = pf.run(None, token_text=_token(resource_access={}), applications=["app-a"], url=URL)
        assert _by(checks, "an application").status == pf.SKIP
        assert [d["audience"] for d in quiet] == [AUDIENCE]

    def test_a_json_payload_is_never_exchanged(self, quiet):
        checks = pf.run(None, token_text=json.dumps(_claims()), applications=["app-a"], url=URL)
        assert _by(checks, "an application").status == pf.SKIP
        assert len(quiet) == 1

    def test_without_an_application_the_exchange_is_a_skip(self, quiet):
        assert _by(pf.run(None, token_text=_token(), url=URL), "an application").status == pf.SKIP

    def test_the_clients_are_read_with_the_leaver_checks_client(self, quiet, monkeypatch):
        from app.services import offboarding
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_URL", ISSUER)
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_CLIENT_ID", "gateway-offboarding")
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "another-secret")
        monkeypatch.setenv("MCP_ALLOWED_CLIENTS", TOOLS)

        class Http(_Admin):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch.object(offboarding, "_http", return_value=Http([_AUDIENCE_CLIENT, _TOOLS_CLIENT])), \
                patch.object(offboarding, "sign_in", return_value={"Authorization": "Bearer checker"}):
            checks = pf.run(None, url=URL)
        assert _by(checks, f"client {AUDIENCE}").status == pf.OK
        assert _by(checks, f"{TOOLS}: PKCE").status == pf.OK
        assert "another-secret" not in _text(checks)

    def test_a_checking_client_that_cannot_sign_in_is_a_skip(self, quiet, monkeypatch):
        from app.services import offboarding
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_URL", ISSUER)
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_CLIENT_ID", "gateway-offboarding")
        monkeypatch.setenv("OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "another-secret")
        with patch.object(offboarding, "sign_in", side_effect=offboarding.OffboardingError("refused")):
            checks = pf.run(None, url=URL)
        assert _by(checks, "Keycloak's clients").status == pf.SKIP

    def test_no_realm_set_stops_after_the_settings(self, quiet, monkeypatch):
        monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "")
        checks = pf.run(None, url=URL)
        assert {c.area for c in checks} == {"settings"}
        assert _by(checks, "KEYCLOAK_ISSUER_URL").status == pf.FAIL
        assert quiet == []


class TestItOnlyReads:
    def test_it_writes_nowhere(self):
        """Runnable on production while it serves: no database write, no
        change at Keycloak, and no request of its own that carries a body
        other than the unauthenticated ping."""
        source = Path(pf.__file__).read_text(encoding="utf-8")
        for call in (".add(", ".commit(", ".delete(", ".post(", ".put(", ".patch(", ".flush(", ".merge("):
            assert call not in source, call

    def test_keycloak_is_asked_for_a_token_only_through_the_gateways_own_call(self):
        """One place sends the secret, and it is the gateway's."""
        source = Path(pf.__file__).read_text(encoding="utf-8")
        assert "client_secret\"]" in source           # read, to say whether it is set
        assert "_post_token" not in source and '"grant_type"' not in source and '"subject_token"' not in source

    def test_nothing_of_it_runs_in_the_gateway(self):
        root = Path(pf.__file__).resolve().parents[2]
        users = [
            str(path.relative_to(root)) for path in (root / "app").rglob("*.py")
            if "mcp_preflight" in path.read_text(encoding="utf-8") and path.name != "mcp_preflight.py"
        ]
        assert users == []

    def test_the_script_takes_a_token_as_a_file_never_as_an_argument(self):
        root = Path(pf.__file__).resolve().parents[2]
        script = (root / "scripts" / "mcp_preflight.py").read_text(encoding="utf-8")
        assert 'metavar="FILE"' in script and "sys.stdin.read()" in script
        assert "print(token" not in script and "access_token" not in script

    def test_the_gateways_own_check_is_asked_not_copied(self):
        source = Path(pf.__file__).read_text(encoding="utf-8")
        for name in ("mcp_gateway.unavailable_reason(", "keycloak.decode_for(", "mcp_gateway.sign_in_refusal(",
                     "mcp_gateway.exchange(", "keycloak._issued_for("):
            assert name in source, name
        assert keycloak.decode_for is not None
