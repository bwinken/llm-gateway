"""``scripts/ad_detector_preflight.py``: what the AD detector module depends
on, checked without writing anything (``app/services/ad_detector_preflight.py``)."""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime

import httpx
import pytest
from sqlmodel import select

from app.models.schema import AdDetectorEvent, AdDetectorSync, AdDetectorUser, AuditLog
from app.services import ad_detector
from app.services import ad_detector_preflight as preflight

SECRET = "test-webhook-secret-0123456789"
CLIENT_SECRET = "the-client-secret-value"
GATEWAY = "https://gateway.test/v1/webhooks/ad-detector"


def _token(**claims) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


class Outside:
    """Keycloak, the detector's API and the gateway's own address, faked."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.token = httpx.Response(200, json={"access_token": _token(aud=["directory-sync", "account"], azp="llm-gateway-directory")})
        self.api = {"users": 200, "groups": 200, "roles": 200}
        self.gateway = httpx.Response(401, json={"detail": {"code": "invalid_signature", "message": "no"}})
        self.unreachable = False
        self.people: list[dict] = [{"username": "someone-in-the-answer"}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable and request.url.host == "directory.test":
            raise httpx.ConnectError("refused")
        if request.url.path.endswith("/token"):
            return self.token
        if request.url.host == "gateway.test":
            return self.gateway
        what = request.url.path.rsplit("/", 1)[-1]
        status = self.api.get(what, 404)
        return httpx.Response(status, json={"data": self.people, "next_cursor": None})


@pytest.fixture()
def outside(monkeypatch):
    for name in (
        "AD_DETECTOR_WEBHOOK_SECRET_NEXT", "AD_DETECTOR_CA_FILE", "AD_DETECTOR_LEAVER_ORG_CODES", "OFFBOARDING_MODE",
        "AD_DETECTOR_MODE", "AD_DETECTOR_ROLE_CHECK_ENABLED", "SSO_PROVIDER", "KEYCLOAK_CLIENT_ID",
        "OFFBOARDING_MAX_PER_RUN", "OFFBOARDING_KEYCLOAK_URL", "OFFBOARDING_KEYCLOAK_CLIENT_ID",
        "OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "OFFBOARDING_KEYCLOAK_CA_FILE", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_CA_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "AD_DETECTOR_ENABLED": "true", "AD_DETECTOR_WEBHOOK_SECRET": SECRET,
        "AD_DETECTOR_API_URL": "https://directory.test/directory/v1", "AD_DETECTOR_WEBHOOK_NAME": "gateway",
        "AD_DETECTOR_KEYCLOAK_URL": "https://keycloak.test/realms/company",
        "AD_DETECTOR_KEYCLOAK_CLIENT_ID": "llm-gateway-directory", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET": CLIENT_SECRET,
    }.items():
        monkeypatch.setenv(name, value)
    fake = Outside()
    transport = httpx.MockTransport(fake)
    for module, name in ((ad_detector, "_api_http"), (preflight, "_http")):
        monkeypatch.setattr(module, name, lambda s: httpx.Client(transport=transport))
    fake.env = monkeypatch
    fake.env_value = lambda name: os.environ.get(name, "")
    return fake


def _by_name(checks) -> dict[str, preflight.Check]:
    return {check.name: check for check in checks}


def _statuses(checks) -> set[str]:
    return {check.status for check in checks}


class TestItOnlyReads:
    def test_everything_in_order_fails_nothing(self, outside, db_session):
        checks = preflight.run(db_session, url=GATEWAY)
        assert preflight.FAIL not in _statuses(checks), [c for c in checks if c.status == preflight.FAIL]
        assert {c.area for c in checks} == {"settings", "receiving", "client", "api", "database"}

    def test_nothing_is_written_and_no_resync_is_asked(self, outside, db_session):
        preflight.run(db_session, url=GATEWAY)
        for table in (AdDetectorEvent, AdDetectorUser, AdDetectorSync, AuditLog):
            assert db_session.exec(select(table)).all() == []
        assert not [r for r in outside.requests if "resync" in r.url.path]
        # What is sent with a method that could change something: the client's own sign-in, and the
        # one request to the gateway that it refuses before reading.
        posts = [(r.url.host, r.url.path.rsplit("/", 1)[-1]) for r in outside.requests if r.method != "GET"]
        assert posts == [("gateway.test", "ad-detector"), ("keycloak.test", "token")]
        by = _by_name(preflight.run(db_session))
        assert by["a resync"].status == preflight.SKIP and "ad_detector_resync.py" in by["a resync"].fix

    def test_the_request_to_the_gateway_is_one_it_refuses(self, outside, db_session):
        preflight.run(db_session, url=GATEWAY)
        [probe] = [r for r in outside.requests if r.url.host == "gateway.test"]
        assert not ad_detector.verify(probe.content, probe.headers["X-Detector-Signature"])

    def test_no_line_holds_a_secret_a_token_or_an_answer(self, outside, db_session):
        outside.env.setenv("AD_DETECTOR_WEBHOOK_SECRET_NEXT", "another-secret-value-123456")
        text = "\n".join(f"{c.name} {c.detail} {c.fix}" for c in preflight.run(db_session, url=GATEWAY))
        for hidden in (SECRET, "another-secret-value-123456", CLIENT_SECRET, "header.", "someone-in-the-answer"):
            assert hidden not in text


class TestSettings:
    def test_not_switched_on_yet_is_to_do_not_a_fault(self, outside, db_session):
        outside.env.setenv("AD_DETECTOR_ENABLED", "")
        by = _by_name(preflight.run(db_session))
        assert by["AD_DETECTOR_ENABLED"].status == preflight.TODO
        # The secret is tried all the same: it is what the switch depends on.
        assert by["the signature check"].status == preflight.OK

    @pytest.mark.parametrize("secret", ["", "too-short"])
    def test_a_secret_that_cannot_work_fails(self, outside, db_session, secret):
        outside.env.setenv("AD_DETECTOR_WEBHOOK_SECRET", secret)
        by = _by_name(preflight.run(db_session))
        assert by["AD_DETECTOR_WEBHOOK_SECRET"].status == preflight.FAIL
        assert by["the signature check"].status == preflight.SKIP

    def test_it_says_what_happens_to_an_account(self, outside, db_session):
        assert "marked for an admin" in _by_name(preflight.run(db_session))["AD_DETECTOR_MODE"].detail
        outside.env.setenv("AD_DETECTOR_MODE", "enforce")
        by = _by_name(preflight.run(db_session))
        assert "disables the account itself" in by["AD_DETECTOR_MODE"].detail
        assert "AD_DETECTOR_MAX_PER_HOUR" not in by  # no cap: nothing to check

    def test_it_says_whether_accounts_are_made(self, outside, db_session):
        name = "accounts for people with a role"
        assert "none is made" in _by_name(preflight.run(db_session))[name].detail
        outside.env.setenv("SSO_PROVIDER", "keycloak")
        detail = _by_name(preflight.run(db_session))[name].detail
        assert "'llm_gateway'" in detail and "monitor and enforce alike" in detail

    def test_a_mode_that_is_not_one_fails(self, outside, db_session):
        outside.env.setenv("AD_DETECTOR_MODE", "enforced")
        by = _by_name(preflight.run(db_session))
        assert by["AD_DETECTOR_MODE"].status == preflight.FAIL and "taken as monitor" in by["AD_DETECTOR_MODE"].detail

    def test_where_the_two_modes_meet_is_said(self, outside, db_session):
        # The mark is shared: the leaver check's hourly run, in enforce, disables whoever is marked.
        assert "with the leaver check" not in _by_name(preflight.run(db_session))
        outside.env.setenv("OFFBOARDING_MODE", "enforce")
        check = _by_name(preflight.run(db_session))["with the leaver check"]
        assert check.status == preflight.WARN and "OFFBOARDING_MODE=enforce" in check.detail
        outside.env.setenv("AD_DETECTOR_MODE", "enforce")
        assert "with the leaver check" not in _by_name(preflight.run(db_session))


class TestTheAddress:
    def test_not_given_is_a_skip_never_a_pass(self, outside, db_session):
        assert _by_name(preflight.run(db_session))["the address the detector posts to"].status == preflight.SKIP

    def test_the_gateways_own_refusal_is_the_right_answer(self, outside, db_session):
        assert _by_name(preflight.run(db_session, url=GATEWAY))["the address the detector posts to"].status == preflight.OK

    @pytest.mark.parametrize("answer", [
        httpx.Response(302, headers={"Location": "https://gateway.test/oauth2/start"}),
        httpx.Response(401, text="<html>sign in</html>"),
        httpx.Response(404, json={"detail": {"code": "not_found", "message": "Not found."}}),
        httpx.Response(200, json={"status": "ok"}),
    ])
    def test_any_other_answer_fails(self, outside, db_session, answer):
        outside.gateway = answer
        assert _by_name(preflight.run(db_session, url=GATEWAY))["the address the detector posts to"].status == preflight.FAIL


class TestTheClientAndTheApi:
    def test_without_the_client_it_is_a_skip_and_taking_events_is_unaffected(self, outside, db_session):
        outside.env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "")
        checks = preflight.run(db_session)
        by = _by_name(checks)
        assert by["the directory client"].status == preflight.SKIP and by["the detector's API"].status == preflight.SKIP
        assert preflight.FAIL not in _statuses(checks)

    def test_the_leaver_checks_client_is_never_used_in_its_place(self, outside, db_session):
        # Explicit, by the owner's decision: a client nobody set for this module is not borrowed.
        for name in ("URL", "CLIENT_ID", "CLIENT_SECRET"):
            outside.env.setenv(f"OFFBOARDING_KEYCLOAK_{name}", outside.env_value(f"AD_DETECTOR_KEYCLOAK_{name}"))
            outside.env.setenv(f"AD_DETECTOR_KEYCLOAK_{name}", "")
        outside.env.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/company")
        check = _by_name(preflight.run(db_session))["the directory client"]
        assert check.status == preflight.SKIP
        assert "AD_DETECTOR_KEYCLOAK_URL, AD_DETECTOR_KEYCLOAK_CLIENT_ID, AD_DETECTOR_KEYCLOAK_CLIENT_SECRET" in check.detail
        assert not [r for r in outside.requests if r.url.path.endswith("/token")]

    def test_a_refused_sign_in_fails_and_names_the_status_only(self, outside, db_session):
        outside.token = httpx.Response(401, json={"error": "unauthorized_client", "client_secret": CLIENT_SECRET})
        check = _by_name(preflight.run(db_session))["sign-in of llm-gateway-directory"]
        assert check.status == preflight.FAIL and "401" in check.detail and CLIENT_SECRET not in check.detail

    def test_an_audience_not_seen_is_a_warning_and_the_call_is_the_proof(self, outside, db_session):
        outside.token = httpx.Response(200, json={"access_token": _token(aud="account", azp="llm-gateway-directory")})
        outside.api["users"] = 401
        by = _by_name(preflight.run(db_session))
        assert by["the token's audience"].status == preflight.WARN and by["users"].status == preflight.FAIL

    def test_groups_and_roles_the_client_may_not_read_are_no_fault(self, outside, db_session):
        outside.api.update(groups=403, roles=403)
        by = _by_name(preflight.run(db_session))
        assert (by["users"].status, by["groups"].status, by["roles"].status) == (preflight.OK, preflight.OK, preflight.OK)

    def test_an_api_not_reached_fails_once(self, outside, db_session):
        outside.unreachable = True
        checks = [c for c in preflight.run(db_session) if c.area == "api"]
        assert [c.name for c in checks][:1] == ["users"] and checks[0].status == preflight.FAIL
        assert "ConnectError" in checks[0].detail and "groups" not in [c.name for c in checks]


class TestTheRoleCheck:
    """``AD_DETECTOR_ROLE_CHECK_ENABLED``: a person who lost the gateway's role is suspended."""

    READ = [{"client_id": "llm_gateway", "name": "read"}]

    def _on(self, outside, *people: dict) -> None:
        outside.env.setenv("AD_DETECTOR_ROLE_CHECK_ENABLED", "true")
        outside.env.setenv("SSO_PROVIDER", "keycloak")
        outside.people = [{"guid": f"g{n}", "username": f"someone-in-the-answer-{n}", **p} for n, p in enumerate(people)]

    def test_off_it_says_what_that_means_and_asks_nothing_more(self, outside, db_session):
        by = _by_name(preflight.run(db_session))
        assert by["AD_DETECTOR_ROLE_CHECK_ENABLED"].status == preflight.OK
        assert "keeps a working API key" in by["AD_DETECTOR_ROLE_CHECK_ENABLED"].detail
        assert "the roles of people" not in by

    def test_on_it_says_what_happens_and_counts_who_holds_a_role(self, outside, db_session):
        self._on(outside, {"roles": self.READ}, {"roles": []}, {"roles": self.READ})
        by = _by_name(preflight.run(db_session))
        assert by["AD_DETECTOR_ROLE_CHECK_ENABLED"].status == preflight.OK
        assert "no account is changed (monitor)" in by["AD_DETECTOR_ROLE_CHECK_ENABLED"].detail
        assert by["the roles of people"].status == preflight.OK and "2 of the first 3" in by["the roles of people"].detail
        outside.env.setenv("AD_DETECTOR_MODE", "enforce")
        assert "disabled until the role is back" in _by_name(preflight.run(db_session))["AD_DETECTOR_ROLE_CHECK_ENABLED"].detail

    def test_on_with_a_sign_in_that_is_not_keycloaks_fails(self, outside, db_session):
        self._on(outside, {"roles": self.READ})
        outside.env.setenv("SSO_PROVIDER", "")
        check = _by_name(preflight.run(db_session))["AD_DETECTOR_ROLE_CHECK_ENABLED"]
        assert check.status == preflight.FAIL and "not Keycloak" in check.detail

    def test_an_answer_that_does_not_say_the_roles_fails(self, outside, db_session):
        self._on(outside, {}, {})
        check = _by_name(preflight.run(db_session))["the roles of people"]
        assert check.status == preflight.FAIL and "list of roles" in check.detail

    def test_nobody_with_a_role_of_the_gateways_client_is_a_warning(self, outside, db_session):
        self._on(outside, {"roles": [{"client_id": "another-app", "name": "read"}]}, {"roles": []})
        check = _by_name(preflight.run(db_session))["the roles of people"]
        assert check.status == preflight.WARN and "KEYCLOAK_CLIENT_ID" in check.fix

    def test_it_names_nobody_and_reads_only(self, outside, db_session):
        self._on(outside, {"roles": self.READ}, {"roles": []})
        checks = preflight.run(db_session)
        assert "someone-in-the-answer" not in "\n".join(f"{c.name} {c.detail} {c.fix}" for c in checks)
        assert {r.method for r in outside.requests if r.url.host == "directory.test"} == {"GET"}


class TestTheDatabase:
    def test_not_read_is_a_skip(self, outside):
        assert _by_name(preflight.run(None))["the module's tables"].status == preflight.SKIP

    def test_everybody_sent_once_is_to_do_until_a_resync_was_seen_whole(self, outside, db_session):
        assert _by_name(preflight.run(db_session))["everybody sent once"].status == preflight.TODO
        db_session.add(AdDetectorSync(sync_id="s1", users_total=1, users_seen=1, aligned=True, completed_at=datetime(2026, 12, 15, 10, 20)))
        db_session.commit()
        assert _by_name(preflight.run(db_session))["everybody sent once"].status == preflight.OK
