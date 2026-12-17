"""Changes in the directory (AD) as its change detector posts them:
``POST /v1/webhooks/ad-detector`` (``app/routers/webhooks_api.py``) and what
an event does to the accounts (``app/services/ad_detector.py``)."""

from __future__ import annotations

import inspect
import json
import os
from datetime import datetime, timedelta

import httpx
import pytest
from sqlmodel import select

from app.models.schema import AdDetectorEvent, AdDetectorSync, AdDetectorUser, AuditLog, User
from app.services import ad_detector, offboarding
from tests.conftest import auth_header

PATH = "/v1/webhooks/ad-detector"
SECRET = "test-webhook-secret-0123456789"
NEXT = "next-webhook-secret-9876543210"
_ids = iter(range(1, 10_000_000))


@pytest.fixture()
def env(monkeypatch):
    for name in (
        "AD_DETECTOR_WEBHOOK_SECRET_NEXT", "AD_DETECTOR_API_URL", "AD_DETECTOR_WEBHOOK_NAME", "AD_DETECTOR_CA_FILE",
        "AD_DETECTOR_KEYCLOAK_URL", "AD_DETECTOR_KEYCLOAK_CLIENT_ID", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET",
        "AD_DETECTOR_MODE",
        "AD_DETECTOR_LEAVER_ORG_CODES", "OFFBOARDING_MODE", "OFFBOARDING_MAX_PER_RUN", "OFFBOARDING_KEYCLOAK_URL",
        "OFFBOARDING_KEYCLOAK_CLIENT_ID", "OFFBOARDING_KEYCLOAK_CLIENT_SECRET", "OFFBOARDING_KEYCLOAK_CA_FILE",
        "OFFBOARDING_KEYCLOAK_ORG_ATTR", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_CA_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
    monkeypatch.setenv("AD_DETECTOR_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(ad_detector, "_last_prune", 0.0)
    return monkeypatch


def _add(db_session, username: str, **fields) -> User:
    user = User(username=username, api_key=f"sk-{username}", **fields)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _reload(db_session, user: User) -> User:
    db_session.expire_all()
    return db_session.get(User, user.id)


def _person(username: str, *, guid: str | None = None, enabled: bool = True, org_code: str = "RD1", rev: int = 1) -> dict:
    return {
        "guid": guid or f"guid-{username.lower()}", "username": username, "email": f"{username}@example.com",
        "display_name": username.title(), "upn": f"{username}@example.com", "enabled": enabled,
        "org_code": org_code, "groups": [], "rev": rev,
    }


def _event(kind: str, user: dict | None = None, change: dict | None = None, **extra) -> dict:
    event = {
        "version": 1, "id": f"{next(_ids):032x}", "type": kind,
        "occurred_at": "2026-12-11T08:30:12Z", "detected_at": "2026-12-11T08:30:40Z",
        "source": {"system": "ad", "domain": "corp.example.com"}, "change": change, **extra,
    }
    if user is not None:
        event["user"] = user
    return event


def _post(client, event, *, secret: str = SECRET, signature: str | None = None, raw: bytes | None = None):
    raw = json.dumps(event).encode() if raw is None else raw
    headers = {"Content-Type": "application/json"}
    if signature != "":
        # As bytes: a header may hold what is not ASCII, and the client refuses to send that as text.
        headers["X-Detector-Signature"] = (ad_detector.sign(secret, raw) if signature is None else signature).encode("latin-1")
    return client.post(PATH, content=raw, headers=headers)


def _taken(client, event) -> None:
    resp = _post(client, event)
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}, resp.text


def ad_detector_row(db_session) -> dict:
    """The module's row on the admin's Status tab."""
    from app.services import system_status

    card = system_status.services_card(db_session, {})
    return next(row for row in card["rows"] if row["id"] == "ad-detector")


def _audit(db_session) -> list[tuple[str, dict]]:
    db_session.expire_all()
    return [(row.actor, json.loads(row.detail)) for row in db_session.exec(select(AuditLog)).all()]


class TestOffUnlessSwitchedOn:
    def test_it_is_a_404_until_the_site_switches_it_on(self, client, db_session):
        resp = _post(client, _event("user.disabled", _person("bob", enabled=False)))
        assert resp.status_code == 404
        assert db_session.exec(select(AdDetectorEvent)).all() == []

    @pytest.mark.parametrize("secret", ["", "too-short"])
    def test_on_without_a_secret_that_can_work_is_off(self, client, env, secret):
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET", secret)
        assert ad_detector.unavailable_reason() is not None
        assert _post(client, _event("user.created", _person("bob")), secret=secret or "x").status_code == 404

    def test_a_second_secret_too_short_is_off_too(self, env):
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET_NEXT", "short")
        assert "AD_DETECTOR_WEBHOOK_SECRET_NEXT" in ad_detector.unavailable_reason()

    def test_only_at_the_versioned_path(self, client, env):
        raw = json.dumps(_event("user.created", _person("bob"))).encode()
        resp = client.post("/webhooks/ad-detector", content=raw, headers={"X-Detector-Signature": ad_detector.sign(SECRET, raw)})
        assert resp.status_code in (404, 405)

    def test_a_setting_that_cannot_work_never_stops_the_start(self, env):
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET", "")
        ad_detector.log_status()  # an error line, never an exception


class TestTheSignatureIsTheSignIn:
    def test_a_signed_event_is_taken(self, client, env, db_session):
        _taken(client, _event("user.created", _person("bob")))
        assert len(db_session.exec(select(AdDetectorEvent)).all()) == 1

    @pytest.mark.parametrize("signature", ["", "0" * 64, "not hex", "é" * 10])
    def test_a_wrong_or_missing_signature_is_a_401_and_nothing_is_kept(self, client, env, db_session, signature):
        bob = _add(db_session, "bob")
        resp = _post(client, _event("user.disabled", _person("bob", enabled=False)), signature=signature)
        assert resp.status_code == 401 and resp.json()["detail"]["code"] == "invalid_signature"
        assert db_session.exec(select(AdDetectorEvent)).all() == []
        assert _reload(db_session, bob).sso_disabled_at is None

    def test_what_cannot_be_a_signature_is_refused_before_the_body_is_read(self, client, env, monkeypatch):
        from app.routers import webhooks_api

        async def never(request):
            raise AssertionError("the body was read")

        monkeypatch.setattr(webhooks_api, "_body", never)
        for signature in ("", "nope", "A" * 64, "0" * 63):
            resp = _post(client, _event("user.created", _person("ann")), signature=signature)
            assert resp.status_code == 401 and resp.json()["detail"]["code"] == "invalid_signature"

    def test_another_secret_does_not_sign_for_this_one(self, client, env):
        assert _post(client, _event("user.created", _person("bob")), secret="another-secret-0123456789").status_code == 401

    def test_it_is_over_the_bytes_as_sent(self, client, env):
        event = _event("user.created", _person("bob"))
        signed = json.dumps(event, indent=2).encode()
        # The same JSON written another way is another body.
        assert _post(client, event, signature=ad_detector.sign(SECRET, signed)).status_code == 401
        assert _post(client, event, raw=signed).status_code == 200

    def test_nothing_of_the_body_is_read_before_the_signature(self, client, env):
        # Not JSON and not signed: a 401, never a 422 that says what the body lacked.
        assert _post(client, None, raw=b"{not json", signature="0" * 64).status_code == 401

    def test_a_second_secret_is_accepted_while_the_secret_changes(self, client, env):
        assert _post(client, _event("user.created", _person("bob")), secret=NEXT).status_code == 401
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET_NEXT", NEXT)
        assert _post(client, _event("user.created", _person("bob")), secret=NEXT).status_code == 200
        assert _post(client, _event("user.created", _person("carol")), secret=SECRET).status_code == 200

    def test_no_key_and_no_token_stand_in_for_it(self, client, env, test_user):
        raw = json.dumps(_event("user.created", _person("bob"))).encode()
        assert client.post(PATH, content=raw, headers=auth_header()).status_code == 401


class TestWhatIsNotAnEvent:
    @pytest.mark.parametrize("raw", [b"{not json", b"[]", b'"text"', b'{"type": "user.created", "version": 1}',
                                     b'{"id": "abc", "version": 1}', b'{"id": 7, "type": "x", "version": 1}'])
    def test_signed_but_not_an_event_is_a_422(self, client, env, raw):
        resp = _post(client, None, raw=raw)
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "validation_error"

    @pytest.mark.parametrize("version", [2, "1", None, True])
    def test_a_version_it_does_not_read_is_refused_not_skipped(self, client, env, db_session, version):
        event = _event("user.disabled", _person("bob", enabled=False))
        event["version"] = version
        resp = _post(client, event)
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "unsupported_version"
        assert db_session.exec(select(AdDetectorEvent)).all() == []

    @pytest.mark.parametrize("field", ["guid", "username", "rev", "enabled"])
    def test_a_person_who_cannot_be_told_apart_is_refused_and_nothing_is_kept(self, client, env, db_session, field):
        bob = _add(db_session, "bob")
        person = _person("bob", enabled=False)
        del person[field]
        resp = _post(client, _event("user.disabled", person))
        assert resp.status_code == 422 and resp.json()["detail"]["code"] == "validation_error"
        assert db_session.exec(select(AdDetectorEvent)).all() == [] and db_session.exec(select(AdDetectorUser)).all() == []
        assert _reload(db_session, bob).sso_disabled_at is None

    def test_the_error_says_what_kind_and_never_the_content(self, client, env):
        person = _person("bob-the-secret-name")
        del person["rev"]
        assert "bob-the-secret-name" not in _post(client, _event("user.created", person)).text

    def test_too_large_a_body_is_refused_before_it_is_read(self, client, env, monkeypatch):
        from app.routers import webhooks_api

        monkeypatch.setattr(webhooks_api, "_MAX_BODY_BYTES", 64)
        assert _post(client, _event("user.created", _person("bob"))).status_code == 413


class TestTakenOnce:
    def test_a_second_delivery_changes_nothing(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        bob = _add(db_session, "bob")
        event = _event("user.disabled", _person("bob", enabled=False, rev=2))
        _taken(client, event)
        assert _reload(db_session, bob).is_disabled is True
        # An admin enables the account again; the same event arrives once more.
        bob = _reload(db_session, bob)
        bob.is_disabled, bob.sso_disabled_at = False, None
        db_session.add(bob)
        db_session.commit()
        _taken(client, event)
        assert _reload(db_session, bob).is_disabled is False
        assert len(db_session.exec(select(AdDetectorEvent)).all()) == 1 and len(_audit(db_session)) == 1

    @pytest.mark.parametrize("kind", ["group.members_changed", "role.updated", "user.roles_changed", "sync.groups",
                                      "sync.roles", "webhook.removed", "something.new"])
    def test_a_type_it_does_nothing_with_is_answered_all_the_same(self, client, env, db_session, kind):
        bob = _add(db_session, "bob")
        # ``user.roles_changed`` names a person by id, name and rev only.
        _taken(client, _event(kind, {"guid": "guid-bob", "username": "bob", "rev": 99}))
        assert db_session.exec(select(AdDetectorUser)).all() == []
        assert _reload(db_session, bob).sso_disabled_at is None

    def test_old_ids_are_dropped_and_the_rev_still_guards(self, client, env, db_session):
        old = datetime(2026, 1, 1)
        db_session.add(AdDetectorEvent(id="old", type="user.created", received_at=old))
        db_session.commit()
        _taken(client, _event("user.created", _person("bob")))
        assert [e.id for e in db_session.exec(select(AdDetectorEvent)).all()] != ["old"]
        assert db_session.get(AdDetectorEvent, "old") is None


class TestLeavers:
    def test_a_person_disabled_in_the_directory_is_marked_for_the_admin(self, client, env, db_session):
        bob, alice = _add(db_session, "bob"), _add(db_session, "alice")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=2)))
        bob = _reload(db_session, bob)
        assert bob.sso_disabled_at is not None and bob.is_disabled is False
        assert _reload(db_session, alice).sso_disabled_at is None
        # Monitoring: the key works until an admin disables the account.
        assert client.get("/v1/me", headers=auth_header("sk-bob")).status_code == 200
        assert _audit(db_session) == []
        assert [p["username"] for p in offboarding.to_review(db_session)] == ["bob"]

    def test_it_marks_with_the_leaver_check_itself_off(self, client, env, db_session):
        assert offboarding.settings()["mode"] == "off"
        bob = _add(db_session, "bob")
        _taken(client, _event("user.deleted", _person("bob", rev=3)))
        assert _reload(db_session, bob).sso_disabled_at is not None

    def test_the_leaver_checks_mode_and_cap_are_not_this_modules(self, client, env, db_session):
        # Explicit, by the owner's decision: OFFBOARDING_* says nothing of what an event does.
        env.setenv("OFFBOARDING_MODE", "enforce")
        bob = _add(db_session, "bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=2)))
        bob = _reload(db_session, bob)
        assert bob.sso_disabled_at is not None and bob.is_disabled is False
        env.setenv("OFFBOARDING_MODE", "monitor")
        env.setenv("OFFBOARDING_MAX_PER_RUN", "0")
        env.setenv("AD_DETECTOR_MODE", "enforce")
        _taken(client, _event("user.created", _person("ann")))
        assert _reload(db_session, bob).is_disabled is True

    @pytest.mark.parametrize("mode", ["enforced", "on", "true", "off"])
    def test_a_typo_never_makes_it_disable(self, client, env, db_session, mode):
        env.setenv("AD_DETECTOR_MODE", mode)
        s = ad_detector.settings()
        assert s["mode"] == "monitor" and s["mode_invalid"] is True
        bob = _add(db_session, "bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=2)))
        bob = _reload(db_session, bob)
        assert bob.sso_disabled_at is not None and bob.is_disabled is False
        assert "AD_DETECTOR_MODE" in ad_detector_row(db_session)["problems"][0]

    @pytest.mark.parametrize("kind", ["user.disabled", "user.deleted"])
    def test_enforce_disables_the_account_and_says_so_in_the_audit_log(self, client, env, db_session, kind):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        bob = _add(db_session, "bob")
        _taken(client, _event(kind, _person("bob", enabled=False, rev=2)))
        assert _reload(db_session, bob).is_disabled is True
        assert client.get("/v1/me", headers=auth_header("sk-bob")).status_code == 403
        [(actor, detail)] = _audit(db_session)
        assert actor == "job:ad-detector" and detail["target"] == "bob" and detail["is_disabled"] is True

    def test_the_state_decides_whatever_type_carried_it(self, client, env, db_session):
        # ``user`` is the person's whole state after the change, in every event about them.
        bob = _add(db_session, "bob")
        _taken(client, _event("user.email_changed", _person("bob", enabled=False, rev=2)))
        assert _reload(db_session, bob).sso_disabled_at is not None

    def test_the_gateways_name_may_differ_in_case(self, client, env, db_session):
        bob = _add(db_session, "Bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False)))
        assert _reload(db_session, bob).sso_disabled_at is not None

    def test_a_service_account_is_never_marked_or_disabled(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        app = _add(db_session, "reporting", is_service_account=True, org_code="RD1")
        _taken(client, _event("user.disabled", _person("reporting", enabled=False, org_code="RD9")))
        app = _reload(db_session, app)
        assert (app.sso_disabled_at, app.is_disabled, app.org_code) == (None, False, "RD1")

    def test_a_person_with_no_account_changes_nothing(self, client, env, db_session):
        _taken(client, _event("user.disabled", _person("nobody", enabled=False)))
        assert db_session.exec(select(User).where(User.username == "nobody")).first() is None

    def test_a_person_who_comes_back_is_unmarked_and_enabled_by_an_admin(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        bob = _add(db_session, "bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=2)))
        _taken(client, _event("user.enabled", _person("bob", enabled=True, rev=3)))
        bob = _reload(db_session, bob)
        assert bob.sso_disabled_at is None and bob.is_disabled is True

    def test_a_name_given_to_a_new_person_is_the_new_persons(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.deleted", _person("bob", guid="guid-old", rev=5)))
        assert _reload(db_session, bob).sso_disabled_at is not None
        assert ad_detector.reported(db_session) == {"bob"}
        _taken(client, _event("user.created", _person("bob", guid="guid-new", rev=1)))
        assert ad_detector.reported(db_session) == set()


class TestOrderDoesNotMatter:
    def test_an_older_state_never_replaces_a_newer_one(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.enabled", _person("bob", enabled=True, rev=5)))
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=4)))  # arrives late
        assert _reload(db_session, bob).sso_disabled_at is None
        assert db_session.get(AdDetectorUser, "guid-bob").rev == 5

    @pytest.mark.parametrize("first", ["user.disabled", "user.dept_changed"])
    def test_a_leaver_is_two_events_in_either_order(self, client, env, db_session, first):
        # Disabled and moved to the leavers' OU in one round: both events carry the same final state.
        bob = _add(db_session, "bob", org_code="RD1")
        final = _person("bob", enabled=False, org_code="Leavers", rev=2)
        kinds = ["user.disabled", "user.dept_changed"]
        for kind in ([first] + [k for k in kinds if k != first]):
            _taken(client, _event(kind, final))
        bob = _reload(db_session, bob)
        assert bob.sso_disabled_at is not None and bob.org_code == "RD1"


class TestDepartments:
    def test_a_person_who_moved_gets_the_directorys_department(self, client, env, db_session):
        bob = _add(db_session, "bob", org_code="RD1")
        _taken(client, _event("user.dept_changed", _person("bob", org_code="RD2", rev=2),
                              {"org_code": {"before": "RD1", "after": "RD2"}}))
        assert _reload(db_session, bob).org_code == "RD2"
        [(actor, detail)] = _audit(db_session)
        assert actor == "job:ad-detector" and detail["org_code"] == {"from": "RD1", "to": "RD2"}

    @pytest.mark.parametrize("org", ["", "rd1", " RD1 "])
    def test_no_value_or_another_spelling_is_no_move(self, client, env, db_session, org):
        bob = _add(db_session, "bob", org_code="RD1")
        _taken(client, _event("user.dept_changed", _person("bob", org_code=org, rev=2)))
        assert _reload(db_session, bob).org_code == "RD1" and _audit(db_session) == []

    def test_the_leavers_ou_is_never_written_as_a_department(self, client, env, db_session):
        env.setenv("AD_DETECTOR_LEAVER_ORG_CODES", "Leavers, Suspended")
        bob = _add(db_session, "bob", org_code="RD1")
        # Moved first, disabled in a later round: still enabled here.
        _taken(client, _event("user.dept_changed", _person("bob", org_code="leavers", rev=2)))
        assert _reload(db_session, bob).org_code == "RD1"

    def test_it_changes_whether_or_not_accounts_are_disabled_here(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "monitor")
        bob = _add(db_session, "bob", org_code="RD1")
        _taken(client, _event("user.dept_changed", _person("bob", org_code="RD2", rev=2)))
        assert _reload(db_session, bob).org_code == "RD2"


class TestWhatIsReportedIsTaken:
    """No cap, by the owner's decision: what the detector reports is taken
    as it is, however many accounts it changes at once."""

    def test_every_leaver_is_disabled_however_many_arrive(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        people = [_add(db_session, f"p{n}") for n in range(30)]
        for person in people:
            _taken(client, _event("user.disabled", _person(person.username, enabled=False, rev=2)))
        assert all(_reload(db_session, p).is_disabled for p in people)
        assert len(_audit(db_session)) == 30

    def test_a_reorganisation_moves_everybody_at_once(self, client, env, db_session):
        people = [_add(db_session, f"p{n}", org_code="RD1") for n in range(30)]
        _resync(client, "s1", [_person(p.username, org_code="RD2", rev=2) for p in people])
        assert {_reload(db_session, p).org_code for p in people} == {"RD2"}
        assert len(_audit(db_session)) == 30

    def test_there_is_no_setting_that_holds_anything_back(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        env.setenv("AD_DETECTOR_MAX_PER_HOUR", "0")  # a setting that was: it is not read
        bob = _add(db_session, "bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=2)))
        assert _reload(db_session, bob).is_disabled is True
        assert "max_per_hour" not in ad_detector.settings()


class TestARename:
    def test_no_account_is_renamed_and_the_admin_is_told_which_carries_the_old_name(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.created", _person("bob", guid="g1", rev=1)))
        _taken(client, _event("user.renamed", _person("robert", guid="g1", rev=2),
                              {"username": {"before": "bob", "after": "robert"}}))
        assert _reload(db_session, bob).username == "bob"
        assert db_session.exec(select(User).where(User.username == "robert")).first() is None
        assert ad_detector.status(db_session)["renamed"] == [{"from": "bob", "to": "robert"}]
        # It goes once the account under the old name is dealt with.
        bob = _reload(db_session, bob)
        bob.is_disabled = True
        db_session.add(bob)
        db_session.commit()
        assert ad_detector.status(db_session)["renamed"] == []


def _resync(client, sync_id: str, users: list[dict], *, total: int | None = None, complete: bool = True) -> None:
    total = len(users) if total is None else total
    _taken(client, _event("sync.started", sync_id=sync_id,
                          resources={"users": {"total": total, "batches": 1}, "groups": {"total": 0, "batches": 0}}))
    if users:
        _taken(client, _event("sync.users", sync_id=sync_id, seq=1, users=users))
    _taken(client, _event("sync.groups", sync_id=sync_id, seq=1, groups=[]))
    if complete:
        _taken(client, _event("sync.completed", sync_id=sync_id, resources={"users": {"sent": total, "batches": 1}}))


class TestAResync:
    def test_everybody_sent_again_is_applied_like_events(self, client, env, db_session):
        bob, ann = _add(db_session, "bob", org_code="RD1"), _add(db_session, "ann", org_code="RD1")
        _resync(client, "s1", [_person("bob", enabled=False, rev=4), _person("ann", org_code="RD2", rev=2)])
        assert _reload(db_session, bob).sso_disabled_at is not None
        assert _reload(db_session, ann).org_code == "RD2"
        sync = db_session.get(AdDetectorSync, "s1")
        assert (sync.aligned, sync.users_seen, sync.users_total, sync.absent) == (True, 2, 2, 0)

    def test_a_person_it_knew_who_is_not_in_a_whole_resync_was_deleted(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.created", _person("bob")))
        _taken(client, _event("user.created", _person("ann")))
        _backdate(db_session)
        _resync(client, "s1", [_person("ann")])
        assert db_session.get(AdDetectorUser, "guid-bob").state == "deleted"
        assert _reload(db_session, bob).sso_disabled_at is not None
        assert db_session.get(AdDetectorSync, "s1").absent == 1

    def test_nothing_is_concluded_from_a_resync_not_seen_whole(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.created", _person("bob")))
        _backdate(db_session)
        _resync(client, "s1", [_person("ann")], total=5)            # a batch was lost
        _resync(client, "s2", [_person("ann")], complete=False)     # it never said it was done
        _taken(client, _event("sync.completed", sync_id="unknown", resources={}))  # its start was never seen
        assert db_session.get(AdDetectorUser, "guid-bob").state == "enabled"
        assert _reload(db_session, bob).sso_disabled_at is None
        assert db_session.get(AdDetectorSync, "s1").aligned is False

    def test_everyone_missing_from_a_whole_resync_is_taken_as_deleted(self, client, env, db_session):
        env.setenv("AD_DETECTOR_MODE", "enforce")
        people = [_add(db_session, f"p{n}") for n in range(30)]
        for person in people:
            _taken(client, _event("user.created", _person(person.username)))
        _backdate(db_session)
        _resync(client, "s1", [_person("zed")])  # the detector lists none of them
        assert all(_reload(db_session, p).is_disabled for p in people)
        sync = db_session.get(AdDetectorSync, "s1")
        assert (sync.aligned, sync.absent) == (True, 30)
        assert "30 the gateway knew were not in it" in " ".join(ad_detector_row(db_session)["lines"])

    def test_a_person_an_event_named_during_the_resync_is_not_missing(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("sync.started", sync_id="s1", resources={"users": {"total": 1, "batches": 1}}))
        _taken(client, _event("user.created", _person("bob")))  # created after the resync took its list
        _taken(client, _event("sync.users", sync_id="s1", seq=1, users=[_person("ann")]))
        _taken(client, _event("sync.completed", sync_id="s1", resources={}))
        assert db_session.get(AdDetectorUser, "guid-bob").state == "enabled"
        assert _reload(db_session, bob).sso_disabled_at is None

    def test_an_older_state_in_a_resync_is_counted_and_not_applied(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.disabled", _person("bob", enabled=False, rev=5)))
        _resync(client, "s1", [_person("bob", enabled=True, rev=4)])
        assert db_session.get(AdDetectorSync, "s1").aligned is True
        assert _reload(db_session, bob).sso_disabled_at is not None

    def test_a_person_taken_as_deleted_who_is_listed_again_is_back(self, client, env, db_session):
        bob = _add(db_session, "bob")
        _taken(client, _event("user.created", _person("bob")))
        _taken(client, _event("user.created", _person("ann")))
        _backdate(db_session)
        _resync(client, "s1", [_person("ann")])
        _resync(client, "s2", [_person("ann"), _person("bob")])
        assert db_session.get(AdDetectorUser, "guid-bob").state == "enabled"
        assert _reload(db_session, bob).sso_disabled_at is None


READ = [{"client_id": "llm_gateway", "name": "read"}]


def _accounts(db_session) -> list[str]:
    """Every account but the one the ``client`` fixture brings."""
    db_session.expire_all()
    return sorted(name for name in db_session.exec(select(User.username)).all() if name != "testuser")


def _made(db_session) -> list[str]:
    """The accounts the audit log says the module made."""
    return [entry["target"] for actor, entry in _audit(db_session) if actor == "job:ad-detector" and entry.get("created")]


class TestAnAccountForWhoMayUseTheGateway:
    """A resync lists everybody with their roles: a person with a role that
    lets them in and no account gets one, as their first sign-in would."""

    @pytest.fixture()
    def keycloak_sign_in(self, env):
        env.setenv("SSO_PROVIDER", "keycloak")
        env.delenv("KEYCLOAK_CLIENT_ID", raising=False)
        return env

    @pytest.mark.parametrize("mode", ["monitor", "enforce"])
    def test_everybody_with_a_role_gets_an_account_in_either_mode(self, client, keycloak_sign_in, db_session, mode):
        keycloak_sign_in.setenv("AD_DETECTOR_MODE", mode)
        people = [{**_person(f"p{n}", org_code="RD1"), "roles": READ} for n in range(30)]
        _resync(client, "s1", people)
        assert _accounts(db_session) == sorted(f"p{n}" for n in range(30))
        one = db_session.exec(select(User).where(User.username == "p0")).one()
        assert (one.display_name, one.org_code, one.affiliation, one.is_disabled) == ("P0", "RD1", "parent", False)
        assert one.api_key and not one.is_service_account
        assert sorted(_made(db_session)) == _accounts(db_session)

    def test_only_a_person_who_is_enabled_with_a_role_that_lets_them_in(self, client, keycloak_sign_in, db_session):
        _resync(client, "s1", [
            {**_person("ann"), "roles": READ},
            {**_person("no-role"), "roles": []},
            {**_person("not-said")},                                                    # no list of roles: not "no role", and no account
            {**_person("elsewhere"), "roles": [{"client_id": "another-app", "name": "read"}]},
            {**_person("realm"), "roles": [{"client_id": None, "name": "read"}]},
            {**_person("gone", enabled=False), "roles": READ},
            {**_person("outside"), "roles": READ, "in_scope": False},
        ])
        assert _made(db_session) == ["ann"]

    def test_the_account_is_the_lower_case_name_keycloak_signs_in_as(self, client, keycloak_sign_in, db_session):
        _resync(client, "s1", [{**_person("Ann.Lee"), "roles": READ}])
        assert _made(db_session) == ["ann.lee"]

    def test_a_name_an_account_already_has_is_left_alone(self, client, keycloak_sign_in, db_session):
        bob = _add(db_session, "Bob", org_code="OLD", display_name="Kept")           # another spelling of the same person
        app = _add(db_session, "robot", is_service_account=True)
        _resync(client, "s1", [{**_person("bob"), "roles": READ}, {**_person("robot"), "roles": READ}])
        assert _accounts(db_session) == ["Bob", "robot"]
        assert _reload(db_session, bob).display_name == "Kept" and _reload(db_session, app).is_service_account is True
        assert _made(db_session) == []

    def test_a_second_resync_makes_nobody_twice(self, client, keycloak_sign_in, db_session):
        _resync(client, "s1", [{**_person("ann"), "roles": READ}])
        _resync(client, "s2", [{**_person("ann", rev=2), "roles": READ}])
        assert _made(db_session) == ["ann"]

    def test_the_leavers_unit_is_nobodys_department(self, client, keycloak_sign_in, db_session):
        keycloak_sign_in.setenv("AD_DETECTOR_LEAVER_ORG_CODES", "leavers")
        _resync(client, "s1", [{**_person("ann", org_code="Leavers"), "roles": READ}])
        db_session.expire_all()
        assert db_session.exec(select(User).where(User.username == "ann")).one().org_code == ""

    def test_nobody_while_sign_in_is_not_keycloaks(self, client, env, db_session):
        # The roles are Keycloak's: with another sign-in they give nothing here.
        _resync(client, "s1", [{**_person("ann"), "roles": READ}])
        assert _accounts(db_session) == []

    def test_an_event_about_one_person_makes_no_account(self, client, keycloak_sign_in, db_session):
        # Only what lists a person's whole roles is read: a resync, and the role check's read.
        _taken(client, _event("user.created", {**_person("ann"), "roles": READ}))
        _taken(client, _event("user.roles_changed", {"guid": "guid-ann", "username": "ann", "rev": 2},
                              {"roles": {"added": READ, "removed": []}}))
        assert _accounts(db_session) == []

    def test_accounts_are_made_as_a_sign_in_makes_them(self):
        assert "auth._sync_user(" in inspect.getsource(ad_detector.provision)

    def test_a_failure_making_them_does_not_fail_the_event(self, client, keycloak_sign_in, db_session, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("no")

        monkeypatch.setattr(ad_detector.auth, "_sync_user", broken)
        _resync(client, "s1", [{**_person("ann"), "roles": READ}])  # every event still answered 200
        assert db_session.get(AdDetectorUser, "guid-ann") is not None


def _backdate(db_session) -> None:
    """What was taken so far was taken a while ago."""
    db_session.expire_all()
    for row in db_session.exec(select(AdDetectorUser)).all():
        row.seen_at -= timedelta(hours=1)
        db_session.add(row)
    db_session.commit()


class TestWhatTheAdminIsTold:
    def test_off_says_why_and_reads_nothing(self, db_session, monkeypatch):
        assert ad_detector.status(db_session)["reason"] == "AD_DETECTOR_ENABLED is not on"

    def test_a_webhook_switched_off_at_the_detector_is_said_until_it_is_back(self, client, env, db_session):
        _taken(client, _event("webhook.disabled", webhook="gateway"))
        assert ad_detector.status(db_session)["off_since"] is not None
        _backdate_events(db_session)
        _taken(client, _event("webhook.enabled", webhook="gateway", change={"disabled_at": "2026-12-11T08:00:00Z"}))
        st = ad_detector.status(db_session)
        assert st["off_since"] is None and st["gap"]["from"] == "2026-12-11T08:00:00Z"

    def test_the_gap_is_closed_by_a_resync_seen_whole(self, client, env, db_session):
        _taken(client, _event("webhook.enabled", webhook="gateway", change={"disabled_at": None}))
        assert ad_detector.status(db_session)["gap"] is not None
        _backdate_events(db_session)
        _resync(client, "s1", [_person("ann")], total=3)
        assert ad_detector.status(db_session)["gap"] is not None
        _resync(client, "s2", [_person("ann")])
        st = ad_detector.status(db_session)
        assert st["gap"] is None and st["sync"]["aligned"] is True and st["people"] == 1

    def test_a_webhook_removed_at_the_detector_is_said(self, client, env, db_session):
        _taken(client, _event("webhook.removed", webhook="gateway"))
        assert ad_detector.status(db_session)["removed_at"] is not None

    def _row(self, db_session) -> dict:
        return ad_detector_row(db_session)

    def test_the_status_tab_has_its_row(self, client, env, db_session):
        # On and nothing taken yet is not "working": it has not been seen to work.
        assert self._row(db_session)["state"] == "idle"
        _taken(client, _event("user.created", _person("ann")))
        row = self._row(db_session)
        assert row["state"] == "ok" and row["problems"] == []
        env.setenv("AD_DETECTOR_ENABLED", "")
        assert self._row(db_session)["state"] == "off"

    def test_what_is_to_look_at_goes_to_needs_attention(self, client, env, db_session):
        # Records of the database, the same on every worker.
        _taken(client, _event("webhook.disabled", webhook="gateway"))
        row = self._row(db_session)
        assert row["state"] == "attention" and len(row["problems"]) == 1
        assert "switched off" in row["problems"][0]
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET", "short")
        row = self._row(db_session)
        assert row["state"] == "attention" and "shorter than 16" in row["problems"][0]
        assert "short" not in json.dumps(row).replace("shorter", "")


def _backdate_events(db_session) -> None:
    db_session.expire_all()
    for row in db_session.exec(select(AdDetectorEvent)).all():
        row.received_at -= timedelta(minutes=5)
        db_session.add(row)
    for row in db_session.exec(select(AdDetectorSync)).all():
        row.started_at -= timedelta(minutes=5)
        db_session.add(row)
    db_session.commit()


class TestTheLeaverCheckKeepsItsMarks:
    def test_the_hourly_check_does_not_unmark_a_person_deleted_from_the_directory(self, client, env, db_session):
        # Keycloak no longer lists a deleted person, which by itself says nothing.
        bob, ann = _add(db_session, "bob"), _add(db_session, "ann")
        _taken(client, _event("user.deleted", _person("bob", rev=3)))
        ann.sso_disabled_at = datetime(2026, 12, 1)
        db_session.add(ann)
        db_session.commit()
        result = offboarding.reconcile(db_session, set() | ad_detector.reported(db_session), mode="monitor")
        assert result["back"] == ["ann"]
        assert _reload(db_session, bob).sso_disabled_at is not None

    def test_the_run_asks_for_it(self):
        assert "ad_detector.reported(session)" in inspect.getsource(offboarding.run)

    def test_off_it_reports_nobody(self, client, env, db_session):
        _taken(client, _event("user.deleted", _person("bob", rev=3)))
        env.setenv("AD_DETECTOR_ENABLED", "")
        assert ad_detector.reported(db_session) == set()


class TestTheDetectorsApi:
    """What the scripts ask the detector (never a request): with the
    module's own Keycloak client, set by name."""

    @pytest.fixture()
    def api(self, env, monkeypatch):
        env.setenv("AD_DETECTOR_KEYCLOAK_URL", "https://keycloak.test/realms/company")
        env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
        env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "s3cret-value")
        env.setenv("AD_DETECTOR_API_URL", "https://directory.test/directory/v1/")
        env.setenv("AD_DETECTOR_WEBHOOK_NAME", "gateway")
        seen: list[httpx.Request] = []
        answers = {"resync": httpx.Response(202, json={"sync_id": "abc", "batch_size": 200, "resources": {"users": 3}})}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={"access_token": "tok-123"})
            if request.url.path.endswith("/resync"):
                return answers["resync"]
            return httpx.Response(200, json={"data": [], "next_cursor": None})

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(ad_detector, "_api_http", lambda s: httpx.Client(transport=transport))
        return seen, answers

    def test_a_resync_is_asked_for_as_the_directory_client(self, api):
        seen, _ = api
        assert ad_detector.resync()["sync_id"] == "abc"
        token, call = seen
        assert b"client_id=llm-gateway-directory" in token.content and b"grant_type=client_credentials" in token.content
        assert (call.method, str(call.url)) == ("POST", "https://directory.test/directory/v1/webhooks/gateway/resync")
        assert call.headers["Authorization"] == "Bearer tok-123"

    def test_a_refusal_names_the_status_and_never_the_body(self, api):
        _, answers = api
        answers["resync"] = httpx.Response(429, json={"detail": "the-detectors-own-words"})
        with pytest.raises(ad_detector.DirectoryError) as exc:
            ad_detector.resync()
        assert "429" in str(exc.value) and "the-detectors-own-words" not in str(exc.value)

    def test_the_leaver_checks_client_is_never_used_in_its_place(self, api, env):
        # Explicit, by the owner's decision: this module's client is set by name or there is none.
        seen, _ = api
        for name in ("URL", "CLIENT_ID", "CLIENT_SECRET"):
            env.setenv(f"OFFBOARDING_KEYCLOAK_{name}", os.environ[f"AD_DETECTOR_KEYCLOAK_{name}"])
            env.setenv(f"AD_DETECTOR_KEYCLOAK_{name}", "")
        env.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/company")
        env.setenv("OFFBOARDING_KEYCLOAK_CA_FILE", "/does/not/exist.pem")
        assert ad_detector.settings()["ca_file"] == ""
        with pytest.raises(ad_detector.DirectoryError) as exc:
            ad_detector.resync()
        assert "AD_DETECTOR_KEYCLOAK_URL, AD_DETECTOR_KEYCLOAK_CLIENT_ID, AD_DETECTOR_KEYCLOAK_CLIENT_SECRET" in str(exc.value)
        assert seen == []

    def test_a_refused_sign_in_names_the_status_and_never_keycloaks_answer(self, env, monkeypatch):
        env.setenv("AD_DETECTOR_KEYCLOAK_URL", "https://keycloak.test/realms/company")
        env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
        env.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "s3cret-value")
        refusal = httpx.Response(401, json={"error": "unauthorized_client", "echo": "s3cret-value"})
        transport = httpx.MockTransport(lambda request: refusal)
        monkeypatch.setattr(ad_detector, "_api_http", lambda s: httpx.Client(transport=transport))
        with pytest.raises(ad_detector.DirectoryError) as exc:
            ad_detector.api_sign_in()
        assert "401" in str(exc.value) and "s3cret-value" not in str(exc.value) and "unauthorized" not in str(exc.value)

    def test_what_is_not_set_is_named(self, api, env):
        env.setenv("AD_DETECTOR_WEBHOOK_NAME", "")
        env.setenv("AD_DETECTOR_API_URL", "")
        with pytest.raises(ad_detector.DirectoryError) as exc:
            ad_detector.resync()
        assert "AD_DETECTOR_API_URL" in str(exc.value) and "AD_DETECTOR_WEBHOOK_NAME" in str(exc.value)


class TestWiring:
    def test_the_route_takes_no_key_no_token_and_no_session(self):
        from fastapi.routing import iter_route_contexts

        from tests.conftest import _build_test_app

        found = [c for c in iter_route_contexts(_build_test_app().routes) if "/webhooks/" in c.path]
        assert [(c.path, sorted(c.methods)) for c in found] == [(PATH, ["POST"])]
        [context] = found
        assert context.route.endpoint.__module__ == "app.routers.webhooks_api"
        # No dependency at all: no API-key auth, no SSO, no request-scoped database session.
        assert [d.call for d in context.dependant.dependencies] == []

    def test_the_service_knows_no_request_and_no_router(self):
        source = inspect.getsource(ad_detector)
        assert "fastapi" not in source and "app.routers" not in source and "app.core.deps" not in source

    def test_the_body_and_the_secret_are_in_no_log_line(self, client, env, db_session):
        from app.core.logger import logger

        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
        try:
            _add(db_session, "bob")
            _post(client, _event("user.disabled", _person("bob", enabled=False, org_code="ORG-IN-THE-BODY")))
            _post(client, _event("user.disabled", _person("bob", enabled=False)), signature="0" * 64)
            person = _person("carol", org_code="ORG-IN-THE-BODY")
            del person["rev"]
            _post(client, _event("user.created", person))
        finally:
            logger.remove(sink)
        text = "\n".join(lines)
        assert "AD detector" in text
        assert SECRET not in text and "ORG-IN-THE-BODY" not in text and "@example.com" not in text
