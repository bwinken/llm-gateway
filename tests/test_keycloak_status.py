"""The admin's *Keycloak connections* card (``system_status.keycloak_card``, on the *Status* tab)
and the three things a worker remembers for it: its signing keys
(``keycloak.keys_status``), its last on-behalf lookup
(``on_behalf_lookup.status``) and its last token exchange
(``mcp_gateway.exchange_status``).

The card shows what the gateway already knows. It asks Keycloak nothing."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core import keycloak
from app.services import mcp_gateway, offboarding
from app.services import on_behalf_lookup as lookup
from tests.conftest import web_auth_header

ISSUER = "https://sso.example.test/realms/company"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"
CLIENT = "llm_gateway"
DIRECTORY_SECRET = "directory-client-s3cret"
GATEWAY_SECRET = "gateway-client-s3cret"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWKS = {"keys": [{
    **pyjwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True),
    "kid": "realm-1", "alg": "RS256", "use": "sig",
}]}

_ENV = (
    "SSO_PROVIDER", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_CLIENT_ID", "KEYCLOAK_JWKS_URL", "KEYCLOAK_CA_FILE",
    "KEYCLOAK_CLIENT_SECRET", "KEYCLOAK_ADMIN_ROLES", "KEYCLOAK_USER_ROLES", "KEYCLOAK_SUBSIDIARY_ROLES",
    "OFFBOARDING_MODE", "OFFBOARDING_KEYCLOAK_URL", "OFFBOARDING_KEYCLOAK_CLIENT_ID",
    "OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "OFFBOARDING_KEYCLOAK_CA_FILE",
    "ON_BEHALF_LOOKUP_ENABLED", "API_KEYCLOAK_TOKEN_ENABLED", "API_TOKEN_ENABLED",
    "MCP_GATEWAY_ENABLED", "MCP_ALLOWED_CLIENTS", "MCP_KEYCLOAK_CLIENT_ID", "MCP_KEYCLOAK_CLIENT_SECRET",
    "MCP_KEYCLOAK_TOKEN_URL",
    "AD_DETECTOR_ENABLED", "AD_DETECTOR_WEBHOOK_SECRET", "AD_DETECTOR_WEBHOOK_SECRET_NEXT", "AD_DETECTOR_API_URL",
    "AD_DETECTOR_KEYCLOAK_URL", "AD_DETECTOR_KEYCLOAK_CLIENT_ID", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET",
)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    """Nothing about Keycloak set, and nothing remembered by this process."""
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    keycloak.reset_keys()
    lookup.reset()
    monkeypatch.setattr(mcp_gateway, "_last_exchange", None)
    yield monkeypatch
    keycloak.reset_keys()
    lookup.reset()


def _keycloak_sign_in(env) -> None:
    env.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    env.setenv("KEYCLOAK_CLIENT_ID", CLIENT)


def _directory(env) -> None:
    env.setenv("OFFBOARDING_KEYCLOAK_URL", ISSUER)
    env.setenv("OFFBOARDING_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
    env.setenv("OFFBOARDING_KEYCLOAK_CLIENT_SECRET", DIRECTORY_SECRET)


def _detector(env) -> None:
    """The AD detector module, served, with its API: what the on-behalf lookup asks."""
    env.setenv("AD_DETECTOR_ENABLED", "true")
    env.setenv("AD_DETECTOR_WEBHOOK_SECRET", "test-webhook-secret-0123456789")
    env.setenv("AD_DETECTOR_KEYCLOAK_URL", ISSUER)
    env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
    env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", DIRECTORY_SECRET)
    env.setenv("AD_DETECTOR_API_URL", "https://directory.test/directory/v1")


def _lookup_row() -> dict:
    """The on-behalf lookup's row: beside the AD detector's on the outside
    services card, whose API it asks (no longer a Keycloak connection)."""
    from app.services import system_status

    (row,) = system_status._rows((("lookup", "On-behalf lookup", system_status._on_behalf_lookup_row),))
    return row


def _view(leavers: dict | None = None, probe: dict | None = None) -> dict:
    """The card, with ``problems``: what its rows send to *Needs attention*.
    ``probe``: what the background status check last found of Keycloak."""
    from app.services import system_status

    view = system_status.keycloak_card(None, {"leavers": leavers or {}, "probes": {"keycloak": probe} if probe else {}})
    view["problems"] = [problem for row in view["rows"] for problem in row["problems"]]
    return view


def _row(view: dict, row_id: str) -> dict:
    return next(row for row in view["rows"] if row["id"] == row_id)


def _mcp_row(leavers: dict | None = None) -> dict:
    """The MCP gateway's own connection to Keycloak: a row of the admin's MCP
    gateway panel (/admin/mcp), no longer of this card."""
    from app.services import system_status

    (row,) = system_status.mcp_sign_in_card(None, {"leavers": leavers or {}})["rows"]
    return row


def _admin() -> dict:
    return web_auth_header(sub="admin", scopes=["admin"])


def _no_call(*args, **kwargs):
    raise AssertionError("the page asked Keycloak")


# ---------------------------------------------------------------------------
# What a worker remembers
# ---------------------------------------------------------------------------

class TestSigningKeys:
    def test_nothing_read_yet(self):
        assert keycloak.keys_status() == {"known": 0, "read_s_ago": None, "failed_s_ago": None, "error": ""}

    def test_a_read_that_worked(self):
        with patch.object(keycloak, "_fetch_jwks", return_value=_JWKS):
            assert keycloak._signing_key("realm-1", {"jwks_url": JWKS_URL, "ca_file": ""}) is not None
        status = keycloak.keys_status()
        assert status["known"] == 1 and status["read_s_ago"] is not None and status["read_s_ago"] < 5
        assert status["failed_s_ago"] is None and status["error"] == ""

    def test_a_failed_read_is_said_and_the_keys_read_before_it_are_kept(self, env):
        s = {"jwks_url": JWKS_URL, "ca_file": ""}
        with patch.object(keycloak, "_fetch_jwks", return_value=_JWKS):
            keycloak._signing_key("realm-1", s)
        env.setattr(keycloak, "_REFETCH_MIN_S", 0.0)
        with patch.object(keycloak, "_fetch_jwks", side_effect=httpx.ConnectTimeout("slow")):
            assert keycloak._signing_key("rotated", s) is None
        status = keycloak.keys_status()
        assert status["known"] == 1 and status["read_s_ago"] is not None
        assert status["failed_s_ago"] is not None and status["error"] == "ConnectTimeout"
        # ... and the next read that works clears it.
        with patch.object(keycloak, "_fetch_jwks", return_value=_JWKS):
            keycloak._signing_key("rotated", s)
        assert keycloak.keys_status()["failed_s_ago"] is None and keycloak.keys_status()["error"] == ""

    def test_the_failure_is_a_kind_never_the_text(self):
        request = httpx.Request("GET", "https://internal-keycloak.corp:8443/realms/company/protocol/openid-connect/certs")
        refused = httpx.HTTPStatusError("503 for url ...", request=request, response=httpx.Response(503, request=request))
        with patch.object(keycloak, "_fetch_jwks", side_effect=refused):
            keycloak._signing_key("realm-1", {"jwks_url": JWKS_URL, "ca_file": ""})
        status = keycloak.keys_status()
        assert status == {"known": 0, "read_s_ago": None, "failed_s_ago": status["failed_s_ago"], "error": "HTTP 503"}
        assert "internal-keycloak" not in json.dumps(status)


class TestLookup:
    def test_off(self):
        status = lookup.status()
        assert status["asked"] is False and status["reason"] == "ON_BEHALF_LOOKUP_ENABLED is not on"
        assert status["answered_s_ago"] is None and status["failed_s_ago"] is None and status["paused"] is False

    def test_on_where_it_cannot_work(self, env):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        status = lookup.status()
        # It is the AD detector module's: with the module off it cannot work.
        assert status["asked"] is True and status["reason"].startswith("the AD detector module is not served")
        _detector(env)
        env.delenv("AD_DETECTOR_API_URL")
        assert lookup.status()["reason"] == "not set: AD_DETECTOR_API_URL"
        # The leaver check's client does not stand in for the module's.
        _directory(env)
        assert lookup.status()["reason"] == "not set: AD_DETECTOR_API_URL"

    def test_an_answer_and_a_failure(self, env):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        _keycloak_sign_in(env)
        _detector(env)
        assert lookup.status()["reason"] == "" and lookup.status()["answered_s_ago"] is None
        # Any verdict is an answer: the detector was reached.
        with patch.object(lookup, "ask", return_value=lookup.Verdict(lookup.UNKNOWN)):
            lookup.resolve("nobody")
        status = lookup.status()
        assert status["answered_s_ago"] is not None and status["failed_s_ago"] is None and not status["paused"]
        with patch.object(lookup, "ask", side_effect=lookup.LookupFailed("the detector's API was not reached: ConnectTimeout")):
            lookup.resolve("somebody")
        status = lookup.status()
        assert status["failed_s_ago"] is not None and status["failure"] == "the detector's API was not reached: ConnectTimeout"
        assert status["paused"] is True

    def test_it_never_raises(self):
        with patch.object(lookup, "settings", side_effect=RuntimeError("env")):
            status = lookup.status()
        assert status["asked"] is False and "RuntimeError" in status["reason"]


class TestExchange:
    @pytest.fixture(autouse=True)
    def _mcp(self, env):
        _keycloak_sign_in(env)
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        env.setenv("KEYCLOAK_CLIENT_SECRET", GATEWAY_SECRET)

    def _answer(self, status: int, body: dict) -> dict:
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(status, json=body)):
            mcp_gateway.exchange("subject-token", "app-a")
        return mcp_gateway.exchange_status()

    def test_none_yet(self):
        assert mcp_gateway.exchange_status() == {"s_ago": None, "error": "", "own": False}

    def test_a_token_given(self):
        status = self._answer(200, {"access_token": "exchanged", "expires_in": 300})
        assert status["s_ago"] is not None and status["error"] == "" and status["own"] is False

    def test_a_refusal_of_the_gateway_itself_is_the_connection(self):
        status = self._answer(401, {"error": "invalid_client", "error_description": "Invalid client or Invalid client credentials"})
        assert status["error"] == "invalid_client" and status["own"] is True

    def test_a_refusal_of_what_was_asked_for_is_not(self):
        status = self._answer(403, {"error": "access_denied", "error_description": "Client not allowed to exchange"})
        assert status["error"] == "access_denied" and status["own"] is False

    def test_keycloak_not_reached(self):
        with patch.object(mcp_gateway, "_post_token", side_effect=httpx.ConnectTimeout("slow")):
            mcp_gateway.exchange("subject-token", "app-a")
        assert mcp_gateway.exchange_status()["error"] == "unreachable" and mcp_gateway.exchange_status()["own"] is True

    def test_an_answer_that_is_not_keycloaks(self):
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(502, text="<html>bad gateway</html>")):
            mcp_gateway.exchange("subject-token", "app-a")
        assert mcp_gateway.exchange_status()["error"] == "http_502" and mcp_gateway.exchange_status()["own"] is True

    def test_an_exchange_that_never_asked_keycloak_says_nothing(self, env):
        env.delenv("KEYCLOAK_CLIENT_SECRET")
        with patch.object(mcp_gateway, "_post_token", side_effect=_no_call):
            assert mcp_gateway.exchange("subject-token", "app-a")["error"] == "not_configured"
        assert mcp_gateway.exchange_status()["s_ago"] is None

    def test_what_is_remembered_holds_no_token_and_no_audience(self):
        self._answer(200, {"access_token": "exchanged-token-value", "expires_in": 300})
        remembered = repr(mcp_gateway._last_exchange) + json.dumps(mcp_gateway.exchange_status())
        assert "exchanged-token-value" not in remembered and "subject-token" not in remembered and "app-a" not in remembered


# ---------------------------------------------------------------------------
# The card's rows
# ---------------------------------------------------------------------------

class TestView:
    def test_with_no_realm_and_nothing_switched_on_every_row_is_off(self):
        view = _view()
        assert [row["id"] for row in view["rows"]] == ["sign-in", "directory", "api-tokens"]
        assert {row["state"] for row in view["rows"]} == {"off"} and _mcp_row()["state"] == "off"
        assert _lookup_row()["state"] == "off"
        assert view["problems"] == [] and "keycloak_sign_in" not in view
        sign_in = _row(view, "sign-in")
        assert sign_in["label"] == "Not set" and "KEYCLOAK_ISSUER_URL" in sign_in["lines"][0]
        assert "AuthCenter" not in json.dumps(view)

    def test_sign_in_says_how_the_last_read_of_the_keys_went(self, env):
        _keycloak_sign_in(env)
        row = _row(_view(), "sign-in")
        assert row["state"] == "idle" and ISSUER in row["lines"][0] and CLIENT in row["lines"][0]
        assert "admin = admin" in row["lines"][1] and "users (parent company) = read" in row["lines"][1]
        with patch.object(keycloak, "_fetch_jwks", return_value=_JWKS):
            keycloak._signing_key("realm-1", keycloak.settings())
        row = _row(_view(), "sign-in")
        assert row["state"] == "ok" and "1 signing key " in row["lines"][-1]
        env.setattr(keycloak, "_REFETCH_MIN_S", 0.0)
        with patch.object(keycloak, "_fetch_jwks", side_effect=httpx.ConnectError("refused")):
            keycloak._signing_key("rotated", keycloak.settings())
        row = _row(_view(), "sign-in")
        assert row["state"] == "attention" and "ConnectError" in row["lines"][-1] and "still used" in row["lines"][-1]

    def test_the_status_check_says_whether_keycloak_answers(self, env):
        _keycloak_sign_in(env)
        answered = {"ok": True, "detail": "2 signing keys read from the realm", "checked": "2026-12-11 14:30",
                    "since": "2026-12-11 09:00", "s_ago": 120.0}
        # This worker has checked no token yet, and the row is green all the same: the check read the keys.
        row = _row(_view(probe=answered), "sign-in")
        assert row["state"] == "ok" and row["label"] == "Answering" and "2 signing keys read" in " ".join(row["lines"])
        silent = {"ok": False, "detail": "the realm's signing keys were not read (ConnectTimeout)",
                  "checked": "2026-12-11 14:30", "since": "2026-12-11 14:05", "s_ago": 120.0}
        view = _view(probe=silent)
        row = _row(view, "sign-in")
        assert row["state"] == "attention" and row["label"] == "Not answering" and "ConnectTimeout" in row["lines"][-1]
        # The check's record is the same on every worker: for Needs attention.
        assert view["problems"] == [
            "Keycloak is not answering since 2026-12-11 14:05: the realm's signing keys were not read (ConnectTimeout)"
        ]
        # This worker's own failed read, older than a check that worked, is no longer the news.
        env.setattr(keycloak, "_REFETCH_MIN_S", 0.0)
        with patch.object(keycloak, "_fetch_jwks", side_effect=httpx.ConnectError("refused")):
            keycloak._signing_key("some-key", keycloak.settings())
        assert _row(_view(), "sign-in")["state"] == "attention"
        assert _row(_view(probe={**answered, "s_ago": 3600.0}), "sign-in")["state"] == "attention"   # the failure is the newer
        assert _row(_view(probe={**answered, "s_ago": 0.0}), "sign-in")["state"] == "ok"

    def test_a_role_in_two_lists_is_a_setting_to_fix(self, env):
        _keycloak_sign_in(env)
        env.setenv("KEYCLOAK_ADMIN_ROLES", "admin,read")
        view = _view()
        assert _row(view, "sign-in")["state"] == "attention"
        assert len(view["problems"]) == 1 and view["problems"][0].startswith("Keycloak role lists: read")

    def test_the_directory_client_by_the_leaver_checks_last_result(self, env):
        _keycloak_sign_in(env)
        env.setenv("OFFBOARDING_MODE", "monitor")
        row = _row(_view({"problem": "", "checked_label": ""}), "directory")
        assert row["state"] == "attention" and "OFFBOARDING_KEYCLOAK_CLIENT_ID" in row["lines"][0]
        _directory(env)
        row = _row(_view({"problem": "", "checked_label": ""}), "directory")
        assert row["state"] == "idle" and row["label"] == "No check yet"
        row = _row(_view({"problem": "", "checked_label": "2026-12-11 09:00"}), "directory")
        assert row["state"] == "ok" and "2026-12-11 09:00" in row["lines"][-1]
        row = _row(_view({"problem": "Keycloak answered 401 to the sign-in", "checked_label": "2026-12-11 10:00"}), "directory")
        assert row["state"] == "attention" and "401" in row["lines"][-1]
        # The check's own trouble is already in Needs attention (leavers.problem): not counted twice.
        assert _view({"problem": "Keycloak answered 401 to the sign-in"})["problems"] == []

    def test_the_lookup_is_the_ad_detectors_and_not_the_directory_clients(self, env):
        # It asks the detector's API as the module's client: the leaver
        # check's client is the leaver check's alone, and off with it.
        _keycloak_sign_in(env)
        _directory(env)
        _detector(env)
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        view = _view()
        assert _row(view, "directory")["state"] == "off" and "lookup" not in [row["id"] for row in view["rows"]]
        row = _lookup_row()
        assert row["state"] == "idle" and row["problems"] == []
        with patch.object(lookup, "ask", return_value=lookup.Verdict(lookup.UNKNOWN)):
            lookup.resolve("nobody")
        row = _lookup_row()
        assert row["state"] == "ok" and "The detector's API answered" in row["lines"][-1]
        lookup.reset()
        with patch.object(lookup, "ask", side_effect=lookup.LookupFailed("the detector's API was not reached: ConnectTimeout")):
            lookup.resolve("somebody")
        row = _lookup_row()
        assert row["state"] == "attention" and "ConnectTimeout" in row["lines"][-1] and "503" in row["lines"][-1]
        # What one worker saw is in its row, never in Needs attention: the next worker may not have seen it.
        assert row["problems"] == []

    def test_the_lookups_row_is_on_the_outside_services_card(self, db_session):
        from app.services import system_status

        ids = [row["id"] for row in system_status.services_card(db_session, {})["rows"]]
        assert ids.index("ad-detector-api") + 1 == ids.index("lookup")
        # The AD detector page keeps its own two rows.
        assert [row["id"] for row in system_status.ad_detector_rows(db_session)] == ["ad-detector", "ad-detector-api"]

    def test_switched_on_where_it_cannot_work_is_a_setting_to_fix(self, env):
        # No realm and no AD detector module: none of the three can work.
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        env.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        view, mcp, looked_up = _view(), _mcp_row(), _lookup_row()
        for row in (looked_up, _row(view, "api-tokens"), mcp):
            assert row["state"] == "attention" and row["label"] == "Cannot work"
        problems = view["problems"] + mcp["problems"] + looked_up["problems"]
        assert len(problems) == 3
        assert sum("KEYCLOAK_ISSUER_URL is not set" in problem for problem in problems) == 2
        assert sum("the AD detector module is not served" in problem for problem in problems) == 1

    def test_settings_that_are_set_and_not_read(self, env):
        _keycloak_sign_in(env)
        env.setenv("API_TOKEN_ENABLED", "true")
        env.setenv("MCP_KEYCLOAK_CLIENT_ID", "gateway-mcp")
        env.setenv("MCP_KEYCLOAK_CLIENT_SECRET", "the-retired-clients-secret")
        view, mcp = _view(), _mcp_row()
        assert _row(view, "api-tokens")["label"] == "Unread settings" and mcp["label"] == "Unread settings"
        text = " ".join(view["problems"] + mcp["problems"])
        assert "API_TOKEN_ENABLED" in text and "MCP_KEYCLOAK_CLIENT_ID" in text and "MCP_KEYCLOAK_CLIENT_SECRET" in text
        # Names only.
        assert "the-retired-clients-secret" not in json.dumps([view, mcp])

    def test_api_tokens_accepted(self, env):
        _keycloak_sign_in(env)
        env.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
        row = _row(_view(), "api-tokens")
        assert row["state"] == "ok" and row["label"] == "Accepted" and CLIENT in row["lines"][0]

    def test_the_mcp_gateway_and_its_exchange(self, env):
        _keycloak_sign_in(env)
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        env.setenv("MCP_ALLOWED_CLIENTS", "llm_gateway_tools")
        row = _mcp_row()
        assert row["state"] == "attention" and row["label"] == "No client secret" and "llm_gateway_tools" in row["lines"][0]
        # Not a setting that cannot work (sign-in does): the startup log says it as information too.
        assert row["problems"] == []
        env.setenv("KEYCLOAK_CLIENT_SECRET", GATEWAY_SECRET)
        assert _mcp_row()["state"] == "idle"
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 60})):
            mcp_gateway.exchange("subject-token", "app-a")
        assert _mcp_row()["state"] == "ok"
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(401, json={"error": "invalid_client"})):
            mcp_gateway.exchange("subject-token", "app-a")
        row = _mcp_row()
        assert row["state"] == "attention" and "invalid_client" in row["lines"][-1] and "KEYCLOAK_CLIENT_SECRET" in row["lines"][-1]
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(403, json={"error": "access_denied"})):
            mcp_gateway.exchange("subject-token", "app-a")
        row = _mcp_row()
        assert row["state"] == "ok" and "not the connection" in row["lines"][-1]

    def test_a_row_that_cannot_be_put_together_spares_the_others(self, env):
        _keycloak_sign_in(env)
        with patch.object(keycloak, "keys_status", side_effect=RuntimeError("boom")):
            view = _view()
        assert len(view["rows"]) == 3
        assert _row(view, "sign-in")["state"] == "attention" and "RuntimeError" in _row(view, "sign-in")["lines"][0]
        assert _row(view, "api-tokens")["state"] == "off"
        with patch.object(lookup, "status", side_effect=RuntimeError("boom")):
            row = _lookup_row()
        assert row["state"] == "attention" and "RuntimeError" in row["lines"][0]

    def test_no_secret_is_in_it(self, env):
        _keycloak_sign_in(env)
        _directory(env)
        env.setenv("OFFBOARDING_MODE", "monitor")
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        env.setenv("KEYCLOAK_CLIENT_SECRET", GATEWAY_SECRET)
        text = json.dumps(_view({"problem": "", "checked_label": "2026-12-11 09:00"}))
        assert DIRECTORY_SECRET not in text and GATEWAY_SECRET not in text


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

def _card(body: str) -> str:
    start = body.index('id="keycloak-status"')
    return body[start:body.index('data-panel="users"')]


class TestPage:
    def test_the_card_is_on_the_status_tab_with_a_row_per_connection(self, client, admin_user):
        body = client.get("/admin", headers=_admin()).text
        assert body.index('data-panel="status"') < body.index('id="keycloak-status"') < body.index('data-panel="users"')
        card = _card(body)
        for row_id in ("sign-in", "directory", "api-tokens"):
            assert f'data-status-row="{row_id}" data-state="off"' in card
        assert "/admin/guide#keycloak-connections" in card
        # Every row names the script that proves it from end to end.
        assert card.count("uv run python scripts/") == 3
        for script in ("keycloak_preflight.py --token FILE", "offboarding_check.py"):
            assert script in card
        # The on-behalf lookup asks the AD detector's API: its row is beside
        # the AD detector's, with the script that asks about one name.
        assert 'data-status-row="lookup"' not in card
        services = body[body.index('id="status-services"'):body.index('id="keycloak-status"')]
        assert services.index('data-status-row="ad-detector-api"') < services.index('data-status-row="lookup" data-state="off"')
        assert "ad_detector_preflight.py --lookup USERNAME" in services
        # The MCP gateway's own connection is on its panel, with its script.
        assert 'data-status-row="mcp"' not in body
        mcp = client.get("/admin/mcp", headers=_admin()).text
        assert 'data-status-row="mcp" data-state="off"' in mcp and "mcp_preflight.py --token FILE" in mcp
        # It shows and changes nothing.
        assert "<form" not in card and "<input" not in card and "<button" not in card

    def test_nothing_wrong_adds_nothing_to_needs_attention(self, client, admin_user):
        body = client.get("/admin", headers=_admin()).text
        assert 'id="statusAttention"' not in body and "system status item" not in body

    def test_a_setting_that_cannot_work_is_under_needs_attention(self, client, admin_user, env):
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")   # with the AD detector module off
        body = client.get("/admin", headers=_admin()).text
        strip = body[body.index('id="adminAttention"'):body.index('data-panel="overview"')]
        assert "1 system status item" in strip and 'id="statusAttention"' in strip
        assert "On-behalf lookup is on but cannot work: the AD detector module is not served" in strip
        assert "gwAdminReveal(&#39;status-services&#39;)" in strip or "gwAdminReveal('status-services')" in strip
        assert 'data-status-row="lookup" data-state="attention"' in body

    def test_opening_the_page_asks_keycloak_nothing(self, client, admin_user, env):
        _keycloak_sign_in(env)
        _directory(env)
        env.setenv("OFFBOARDING_MODE", "monitor")
        env.setenv("ON_BEHALF_LOOKUP_ENABLED", "true")
        env.setenv("API_KEYCLOAK_TOKEN_ENABLED", "true")
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        env.setenv("KEYCLOAK_CLIENT_SECRET", GATEWAY_SECRET)
        with (
            patch.object(keycloak, "_fetch_jwks", side_effect=_no_call),
            patch.object(offboarding, "_http", side_effect=_no_call),
            patch.object(lookup, "_http", side_effect=_no_call),
            patch.object(mcp_gateway, "_post_token", side_effect=_no_call),
            patch.object(httpx, "get", side_effect=_no_call),
            patch.object(httpx, "post", side_effect=_no_call),
        ):
            resp = client.get("/admin", headers=_admin())
            mcp = client.get("/admin/mcp", headers=_admin())
        assert resp.status_code == 200 and mcp.status_code == 200
        card = _card(resp.text)
        assert 'data-status-row="sign-in" data-state="idle"' in card
        assert 'data-status-row="api-tokens" data-state="ok"' in card
        assert 'data-status-row="mcp" data-state="idle"' in mcp.text
        for text in (resp.text, mcp.text):
            assert DIRECTORY_SECRET not in text and GATEWAY_SECRET not in text

    def test_a_card_that_cannot_be_read_does_not_take_the_page_down(self, client, admin_user):
        from app.services import system_status

        def boom(session, leavers):
            raise RuntimeError("boom")

        cards = tuple((card_id, title, boom if card_id == "keycloak-status" else build)
                      for card_id, title, build in system_status.CARDS)
        with patch.object(system_status, "CARDS", cards):
            resp = client.get("/admin", headers=_admin())
        assert resp.status_code == 200
        assert "This card could not be read (RuntimeError)" in _card(resp.text) and "boom" not in _card(resp.text)
        # The other cards are still there.
        assert 'data-status-row="db-connection"' in resp.text

    def test_what_a_client_or_keycloak_sent_is_escaped(self, client, admin_user, env):
        _keycloak_sign_in(env)
        env.setenv("MCP_GATEWAY_ENABLED", "true")
        env.setenv("KEYCLOAK_CLIENT_SECRET", GATEWAY_SECRET)
        with patch.object(mcp_gateway, "_post_token", return_value=httpx.Response(400, json={"error": "<script>alert(1)</script>"})):
            mcp_gateway.exchange("subject-token", "app-a")
        # Keycloak's words about the exchange are on the MCP gateway's panel.
        body = client.get("/admin/mcp", headers=_admin()).text
        card = body[body.index('id="mcp-sign-in"'):body.index('id="status-mcp"')]
        assert "<script>alert(1)</script>" not in body and "&lt;script&gt;alert(1)&lt;/script&gt;" in card
