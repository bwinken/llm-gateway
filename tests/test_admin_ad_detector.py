"""The admin's AD detector page (``GET /admin/ad-detector``,
``app/routers/admin/ad_detector_panel.py``): the webhook and the mode, the
last resync and the button that asks for everybody again
(``POST /admin/ad-detector/resync``), the accounts of the people the
directory reports as having left, and who changed and what
(``ad_detector.changes``)."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from sqlmodel import select

from app.models.schema import AdDetectorEvent, AdDetectorSync, AuditLog
from app.services import ad_detector
from tests.conftest import web_auth_header
from tests.test_ad_detector import _add, _event, _person, _resync, _taken, env  # noqa: F401  (env is a fixture)

PAGE = "/admin/ad-detector"


def _admin() -> dict:
    return web_auth_header(sub="admin", scopes=["admin"])


def _page(client, **params) -> str:
    resp = client.get(PAGE, params=params, headers=_admin())
    assert resp.status_code == 200, resp.text
    return resp.text


def _card(body: str, card_id: str) -> str:
    """One card of the page: from its element to the next card's."""
    from app.services import admin_nav

    ids = [section.id for section in admin_nav.AD_SECTIONS]
    start = body.index(f'id="{card_id}"')
    later = ids[ids.index(card_id) + 1:]
    end = body.index(f'id="{later[0]}"') if later else body.index("{# gw-shell #}") if "{# gw-shell #}" in body else len(body)
    return body[start:end]


def _events(body: str) -> list[str]:
    return re.findall(r'data-ad-event="([^"]+)"', _card(body, "ad-changes"))


@pytest.fixture()
def api(env, monkeypatch):  # noqa: F811
    """The detector's API and the module's Keycloak client behind a fake."""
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
        return answers["resync"]

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(ad_detector, "_api_http", lambda s: httpx.Client(transport=transport))
    return seen, answers


class TestThePage:
    def test_off_it_opens_and_says_so(self, client, admin_user):
        body = _page(client)
        status = _card(body, "ad-status")
        assert 'data-ad-served="no"' in status and 'data-ad-webhook="off"' in status
        assert "AD_DETECTOR_ENABLED is not on" in status
        assert re.search(r'id="adResyncBtn"[^>]*\bdisabled\b', body)
        assert "The webhook is not served" in _card(body, "ad-resync")

    def test_it_says_which_mode_is_in_force(self, client, env, admin_user):  # noqa: F811
        body = _page(client)
        assert 'data-ad-mode="monitor"' in body and "marked for an admin" in _card(body, "ad-status")
        env.setenv("AD_DETECTOR_MODE", "enforce")
        status = _card(_page(client), "ad-status")
        assert 'data-ad-mode="enforce"' in status and "disabled by the gateway" in status
        env.setenv("AD_DETECTOR_MODE", "enforced")   # a typo is monitor, and said
        status = _card(_page(client), "ad-status")
        assert 'data-ad-mode="monitor"' in status and "neither monitor nor enforce" in status

    def test_a_secret_that_cannot_work_is_said_and_never_shown(self, client, env, admin_user):  # noqa: F811
        env.setenv("AD_DETECTOR_WEBHOOK_SECRET", "short")
        body = _page(client)
        assert 'data-ad-webhook="cannot-work"' in body and "shorter than 16" in body
        assert "short" not in body.replace("shorter", "")

    def test_the_two_status_rows_are_the_status_tabs(self, client, env, db_session, admin_user):  # noqa: F811
        from app.services import system_status

        _taken(client, _event("webhook.disabled", webhook="gateway"))
        rows = {row["id"]: row for row in system_status.services_card(db_session, {})["rows"]}
        status = _card(_page(client), "ad-status")
        assert re.findall(r'data-status-row="([^"]+)"', status) == ["ad-detector", "ad-detector-api"]
        assert 'data-status-row="ad-detector" data-state="attention"' in status
        assert rows["ad-detector"]["lines"][-1].split(":")[0] in status   # the same words in both places

    def test_admins_only(self, client, test_user):
        user = web_auth_header(sub=test_user.username, scopes=["read"])
        assert client.get(PAGE, headers=user).status_code == 403
        assert client.post(PAGE + "/resync", headers=user).status_code == 403

    def test_opening_it_asks_the_detector_nothing(self, client, api, db_session, admin_user):
        seen, _ = api
        _taken(client, _event("user.created", _person("ann")))
        _page(client)
        _page(client, show="all")
        assert seen == []

    def test_a_part_that_cannot_be_read_does_not_take_the_page_down(self, client, env, admin_user, monkeypatch):  # noqa: F811
        def broken(*args, **kwargs):
            raise RuntimeError("no such column")

        monkeypatch.setattr(ad_detector, "changes", broken)
        body = _page(client)
        assert "The events could not be read" in _card(body, "ad-changes")
        assert 'id="adResyncBtn"' in body


class TestWhoChangedAndWhat:
    def test_an_event_names_the_person_and_what_differed_from_the_state_kept(self, client, env, db_session, admin_user):  # noqa: F811
        _add(db_session, "bob", org_code="RD1")
        _taken(client, _event("user.created", _person("bob")))
        _taken(client, _event("user.dept_changed", _person("bob", org_code="RD2", rev=2)))
        _taken(client, _event("user.disabled", _person("bob", enabled=False, org_code="RD2", rev=3)))
        db_session.expire_all()
        kept = {row.type: (row.username, row.detail) for row in db_session.exec(select(AdDetectorEvent)).all()}
        assert kept == {
            "user.created": ("bob", "first seen: enabled, department RD1"),
            "user.dept_changed": ("bob", "department RD1 → RD2"),
            "user.disabled": ("bob", "disabled"),
        }
        changes = _card(_page(client), "ad-changes")
        assert _events(_page(client)) == ["user.disabled", "user.dept_changed", "user.created"]   # newest first
        assert "department RD1 → RD2" in changes and "Marked, still active" in changes
        assert 'href="/admin?q=bob#users"' in changes

    def test_what_differed_is_read_from_the_states_never_from_the_change(self, client, env, db_session):  # noqa: F811
        _taken(client, _event("user.created", _person("bob")))
        _taken(client, _event("user.dept_changed", _person("bob", org_code="RD3", rev=2),
                              change={"org_code": {"before": "what-the-event-claims", "after": "RD3"}}))
        db_session.expire_all()
        row = db_session.exec(select(AdDetectorEvent).where(AdDetectorEvent.type == "user.dept_changed")).one()
        assert row.detail == "department RD1 → RD3"

    def test_a_rename_an_older_state_and_a_second_event_of_one_change(self, client, env, db_session):  # noqa: F811
        _taken(client, _event("user.created", _person("bob", rev=5)))
        _taken(client, _event("user.renamed", _person("robert", guid="guid-bob", rev=6)))
        _taken(client, _event("user.groups_changed", _person("robert", guid="guid-bob", rev=6)))
        _taken(client, _event("user.email_changed", _person("robert", guid="guid-bob", rev=2)))
        _taken(client, _event("user.deleted", _person("robert", guid="guid-bob", rev=7)))
        db_session.expire_all()
        kept = {row.type: (row.username, row.detail) for row in db_session.exec(select(AdDetectorEvent)).all()}
        assert kept["user.renamed"] == ("robert", "renamed from bob")
        assert kept["user.groups_changed"][1].startswith("nothing new")
        assert kept["user.email_changed"][1].startswith("older than the state kept")
        assert kept["user.deleted"] == ("robert", "deleted")

    def test_nothing_of_the_body_but_the_name_is_kept(self, client, env, db_session):  # noqa: F811
        person = {**_person("bob"), "email": "bob.secret@example.com", "display_name": "Bob The Secret", "groups": ["g-secret"]}
        _taken(client, _event("user.created", person, change={"note": "the-events-own-words"}))
        db_session.expire_all()
        [row] = db_session.exec(select(AdDetectorEvent)).all()
        kept = json.dumps([row.id, row.type, row.detail, row.username])
        for word in ("bob.secret", "Bob The Secret", "g-secret", "the-events-own-words"):
            assert word not in kept

    def test_an_event_about_a_person_without_their_whole_state_names_them_and_applies_nothing(self, client, env, db_session):  # noqa: F811
        _taken(client, _event("user.roles_changed", {"guid": "guid-bob", "username": "bob", "rev": 9},
                              change={"roles": {"added": [], "removed": []}}))
        db_session.expire_all()
        [row] = db_session.exec(select(AdDetectorEvent)).all()
        assert (row.username, row.detail) == ("bob", "")
        assert ad_detector.status(db_session)["people"] == 0

    def test_the_list_can_be_narrowed(self, client, env, db_session, admin_user):  # noqa: F811
        _add(db_session, "bob")
        _add(db_session, "robot", is_service_account=True)
        _taken(client, _event("user.created", _person("bob")))
        _taken(client, _event("user.created", _person("stranger")))
        _taken(client, _event("user.created", _person("robot")))      # a service account's name is not a person's account
        _taken(client, _event("webhook.disabled", webhook="gateway"))
        assert _events(_page(client)) == ["user.created"]                         # people with an account, the default
        assert _events(_page(client, show="accounts")) == ["user.created"]
        assert len(_events(_page(client, show="people"))) == 3
        assert sorted(_events(_page(client, show="all"))) == ["user.created"] * 3 + ["webhook.disabled"]
        assert _events(_page(client, show="nonsense")) == ["user.created"]
        assert 'data-ad-show="accounts"' in _page(client) and 'aria-pressed="true" data-ad-show="people"' in _page(client, show="people")

    def test_at_most_so_many_newest_first(self, client, env, db_session):  # noqa: F811
        for rev in range(1, 6):
            _taken(client, _event("user.groups_changed", _person("bob", rev=rev)))
        found = ad_detector.changes(db_session, show="people", limit=3)
        assert len(found) == 3 and found[0]["at"] >= found[-1]["at"]
        assert found[0]["label"] == "Groups changed" and found[0]["account"] is None

    def test_a_resyncs_events_say_how_it_went(self, client, env, db_session, admin_user):  # noqa: F811
        _taken(client, _event("user.created", _person("gone")))
        for row in db_session.exec(select(ad_detector.AdDetectorUser)).all():
            row.seen_at = row.seen_at.replace(year=row.seen_at.year - 1)
            db_session.add(row)
        db_session.commit()
        _resync(client, "s1", [_person("ann"), _person("bob")])
        db_session.expire_all()
        kept = {row.type: row.detail for row in db_session.exec(select(AdDetectorEvent)).all()}
        assert kept["sync.started"] == "2 people announced" and kept["sync.users"] == "2 people"
        assert kept["sync.completed"] == "seen whole: 2 people; 1 not in it, taken as deleted"
        _resync(client, "s2", [_person("ann")], total=4)
        db_session.expire_all()
        details = [row.detail for row in db_session.exec(select(AdDetectorEvent).where(AdDetectorEvent.type == "sync.completed")).all()]
        assert "not seen whole: 1 of 4 people; nothing is concluded from it" in details

    def test_what_a_person_is_called_is_escaped(self, client, env, db_session, admin_user):  # noqa: F811
        _taken(client, _event("user.created", _person("<b>x</b>", org_code="<i>RD</i>")))
        body = _page(client, show="people")
        assert "<b>x</b>" not in body and "<i>RD</i>" not in body and "&lt;b&gt;x&lt;/b&gt;" in body


class TestAccountsOfPeopleWhoLeft:
    def test_the_accounts_the_directory_reports_as_left_active_first(self, client, env, db_session, admin_user):  # noqa: F811
        _add(db_session, "ann")
        _add(db_session, "bob")
        _add(db_session, "cat", is_disabled=True)
        _add(db_session, "robot", is_service_account=True)
        for name in ("bob", "cat", "robot"):
            _taken(client, _event("user.disabled", _person(name, enabled=False)))
        _taken(client, _event("user.created", _person("ann")))
        found = ad_detector.left(db_session)
        assert [(entry["username"], entry["state"], entry["is_disabled"]) for entry in found] == [
            ("bob", "disabled", False), ("cat", "disabled", True),
        ]
        assert found[0]["marked_at"] is not None
        card = _card(_page(client), "ad-left")
        assert re.findall(r'data-ad-left="([^"]+)" data-active="([^"]+)"', card) == [("bob", "yes"), ("cat", "no")]
        assert "yours to disable" in card and 'href="/admin?q=bob#users"' in card

    def test_it_reads_and_changes_nothing(self, client, env, db_session, admin_user):  # noqa: F811
        bob = _add(db_session, "bob")
        _taken(client, _event("user.deleted", _person("bob")))
        before = db_session.exec(select(AuditLog)).all()
        _page(client)
        _page(client, show="all")
        db_session.expire_all()
        assert db_session.get(type(bob), bob.id).is_disabled is False
        assert len(db_session.exec(select(AuditLog)).all()) == len(before)

    def test_nobody_is_said_so(self, client, env, admin_user):  # noqa: F811
        assert "Nobody with an account here is reported" in _card(_page(client), "ad-left")


class TestTheResyncButton:
    def test_it_asks_the_detector_as_the_script_does(self, client, api, db_session, admin_user):
        seen, _ = api
        assert not re.search(r'id="adResyncBtn"[^>]*\bdisabled\b', _page(client))
        resp = client.post(PAGE + "/resync", headers={**_admin(), "Accept": "application/json"})
        assert resp.status_code == 200 and resp.json() == {"ok": True, "sync_id": "abc", "people": 3}
        token, call = seen
        assert b"client_id=llm-gateway-directory" in token.content
        assert (call.method, str(call.url)) == ("POST", "https://directory.test/directory/v1/webhooks/gateway/resync")
        row = db_session.exec(select(AuditLog).where(AuditLog.path == PAGE + "/resync")).one()
        detail = json.loads(row.detail)
        assert row.actor == "admin" and detail["ad_detector_resync"] == "asked" and detail["sync_id"] == "abc"
        assert detail["mode"] == "monitor"

    def test_a_plain_form_post_goes_back_to_the_page(self, client, api, admin_user):
        resp = client.post(PAGE + "/resync", headers=_admin(), follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"] == PAGE

    def test_a_refusal_is_its_status_and_never_the_detectors_words(self, client, api, db_session, admin_user):
        _, answers = api
        answers["resync"] = httpx.Response(429, json={"detail": "the-detectors-own-words"})
        resp = client.post(PAGE + "/resync", headers={**_admin(), "Accept": "application/json"})
        assert resp.status_code == 502
        assert "HTTP 429" in resp.json()["detail"] and "every ten minutes" in resp.json()["detail"]
        assert "the-detectors-own-words" not in resp.text
        row = db_session.exec(select(AuditLog).where(AuditLog.path == PAGE + "/resync")).one()
        assert json.loads(row.detail)["ad_detector_resync"] == "not done"
        assert "s3cret-value" not in row.detail and "tok-123" not in row.detail

    def test_nothing_is_asked_while_the_webhook_is_not_served(self, client, api, env, admin_user):  # noqa: F811
        seen, _ = api
        env.setenv("AD_DETECTOR_ENABLED", "")
        resp = client.post(PAGE + "/resync", headers={**_admin(), "Accept": "application/json"})
        assert resp.status_code == 409 and "not served" in resp.json()["detail"]
        assert seen == []

    def test_what_is_not_set_is_named_and_nothing_is_asked(self, client, api, env, admin_user):  # noqa: F811
        seen, _ = api
        env.setenv("AD_DETECTOR_WEBHOOK_NAME", "")
        resp = client.post(PAGE + "/resync", headers={**_admin(), "Accept": "application/json"})
        assert resp.status_code == 409 and "AD_DETECTOR_WEBHOOK_NAME" in resp.json()["detail"]
        assert seen == []
        card = _card(_page(client), "ad-resync")
        assert "AD_DETECTOR_WEBHOOK_NAME" in card and re.search(r'id="adResyncBtn"[^>]*\bdisabled\b', card)

    def test_the_page_asks_before_it_posts(self, client, api, admin_user):
        body = _page(client)
        script = body[body.index("btn.addEventListener('click'"):]
        assert script.index("gwConfirm(") < script.index("gwPost('/admin/ad-detector/resync'")
        assert "confirm(" not in script.replace("gwConfirm(", "") and "alert(" not in script

    def test_the_last_resync_and_a_gap_are_on_the_card(self, client, env, db_session, admin_user):  # noqa: F811
        assert "No resync has been seen yet" in _card(_page(client), "ad-resync")
        _taken(client, _event("webhook.enabled", webhook="gateway", change={"disabled_at": "2026-12-11T08:00:00Z"}))
        assert "data-ad-gap" in _card(_page(client), "ad-resync")
        for row in db_session.exec(select(AdDetectorEvent)).all():
            row.received_at = row.received_at.replace(year=row.received_at.year - 1)
            db_session.add(row)
        db_session.commit()
        _resync(client, "s1", [_person("ann")], total=3)
        assert "Not seen whole" in _card(_page(client), "ad-resync")
        _resync(client, "s2", [_person("ann")])
        card = _card(_page(client), "ad-resync")
        assert "Seen whole" in card and "data-ad-gap" not in card
        assert db_session.exec(select(AdDetectorSync)).all()
        # The event that closed the gap says so in the list too.
        assert "switched off since 2026-12-11T08:00:00Z" in _card(_page(client, show="all"), "ad-changes")
