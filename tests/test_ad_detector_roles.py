"""The AD detector's role check (``app/services/ad_detector_roles.py``): a
person who lost the gateway's role is suspended until they have it back."""

from __future__ import annotations

import inspect
import json

import httpx
import pytest
from sqlmodel import select

from app.models.schema import AdDetectorAccess, AuditLog, ScheduledJob, User
from app.services import ad_detector, ad_detector_roles, scheduler

CLIENT = "llm_gateway"  # KEYCLOAK_CLIENT_ID's default: the client people sign in with
READ = [{"client_id": CLIENT, "name": "read"}]
ADMIN = [{"client_id": CLIENT, "name": "admin"}]


def _entry(username: str, roles: list | None, **extra) -> dict:
    entry = {"guid": f"guid-{username.lower()}", "username": username, "enabled": True, "rev": 1, **extra}
    if roles is not None:
        entry["roles"] = roles
    return entry


class _Directory:
    """The detector's API, faked: what it lists, page by page."""

    def __init__(self) -> None:
        self.people: list[dict] = []
        self.seen: list[httpx.Request] = []
        self.fail_page: int | None = None
        self.page_size = 500

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "tok-123"})
        start = int(request.url.params.get("cursor") or 0)
        if self.fail_page is not None and start // self.page_size == self.fail_page:
            return httpx.Response(500, json={"detail": "the-detectors-own-words"})
        chunk = self.people[start:start + self.page_size]
        more = start + self.page_size < len(self.people)
        return httpx.Response(200, json={"users": chunk, "next_cursor": str(start + self.page_size) if more else None})


@pytest.fixture()
def directory(monkeypatch):
    for name in (
        "AD_DETECTOR_WEBHOOK_SECRET_NEXT", "AD_DETECTOR_WEBHOOK_NAME", "AD_DETECTOR_CA_FILE", "AD_DETECTOR_MODE",
        "AD_DETECTOR_LEAVER_ORG_CODES", "AD_DETECTOR_ROLE_CHECK_INTERVAL_S", "KEYCLOAK_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
    monkeypatch.setenv("AD_DETECTOR_WEBHOOK_SECRET", "test-webhook-secret-0123456789")
    monkeypatch.setenv("AD_DETECTOR_ROLE_CHECK_ENABLED", "true")
    monkeypatch.setenv("AD_DETECTOR_MODE", "enforce")
    monkeypatch.setenv("SSO_PROVIDER", "keycloak")
    monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_URL", "https://keycloak.test/realms/company")
    monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_ID", "llm-gateway-directory")
    monkeypatch.setenv("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "s3cret-value")
    monkeypatch.setenv("AD_DETECTOR_API_URL", "https://directory.test/directory/v1")
    monkeypatch.setattr(ad_detector_roles, "_PAUSE_S", 0.0)
    fake = _Directory()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(ad_detector, "_api_http", lambda s: httpx.Client(transport=transport))
    fake.env = monkeypatch
    return fake


def _add(db_session, username: str, **fields) -> User:
    user = User(username=username, api_key=f"sk-{username}", **fields)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _reload(db_session, user: User) -> User:
    db_session.expire_all()
    return db_session.get(User, user.id)


def _all_audit(db_session) -> list[tuple[str, dict]]:
    db_session.expire_all()
    return [(row.actor, json.loads(row.detail)) for row in db_session.exec(select(AuditLog)).all()]


def _audit(db_session) -> list[tuple[str, dict]]:
    """What the check did to accounts that were there (not the ones it made)."""
    return [(actor, entry) for actor, entry in _all_audit(db_session) if not entry.get("created")]


def _made(db_session) -> list[str]:
    return [entry["target"] for _, entry in _all_audit(db_session) if entry.get("created")]


def _check(db_session, directory, *people: dict) -> str:
    """One run of the check against what the directory lists now."""
    directory.people = list(people)
    db_session.expire_all()
    return ad_detector_roles.run(db_session)


def _row(db_session) -> dict:
    from app.services import system_status

    card = system_status.services_card(db_session, {})
    return next(row for row in card["rows"] if row["id"] == "ad-detector")


class TestOffUnlessAskedFor:
    def test_it_is_off_by_default_and_the_job_does_not_run(self, directory):
        assert ad_detector_roles.JOB.interval() == 3600.0
        directory.env.setenv("AD_DETECTOR_ROLE_CHECK_ENABLED", "")
        assert ad_detector_roles.is_enabled() is False and ad_detector_roles.JOB.interval() == 0

    @pytest.mark.parametrize("name, value, says", [
        ("AD_DETECTOR_ENABLED", "", "AD detector module"),
        ("AD_DETECTOR_WEBHOOK_SECRET", "short", "AD detector module"),
        ("SSO_PROVIDER", "authcenter", "not Keycloak"),
        ("AD_DETECTOR_API_URL", "", "AD_DETECTOR_API_URL"),
        ("AD_DETECTOR_KEYCLOAK_CLIENT_SECRET", "", "AD_DETECTOR_KEYCLOAK_CLIENT_SECRET"),
    ])
    def test_on_without_what_it_needs_reads_nobody_and_says_why(self, directory, db_session, name, value, says):
        directory.env.setenv(name, value)
        assert says in ad_detector_roles.unavailable_reason()
        assert ad_detector_roles.JOB.interval() == 0
        assert _check(db_session, directory, _entry("bob", READ)).startswith("off: ")
        assert directory.seen == [] and db_session.exec(select(AdDetectorAccess)).all() == []

    def test_the_interval_is_its_own_setting(self, directory):
        directory.env.setenv("AD_DETECTOR_ROLE_CHECK_INTERVAL_S", "900")
        assert ad_detector_roles.JOB.interval() == 900.0

    def test_the_gateway_runs_it_and_the_status_tab_knows_it(self):
        from app import main
        from app.services import system_status

        assert ad_detector_roles.JOB in system_status.jobs()
        assert ad_detector_roles.JOB_NAME in system_status._JOB_LABELS
        assert "ad_detector_roles.JOB" in inspect.getsource(main)


class TestChangedAndWithoutARole:
    def test_the_first_read_is_a_baseline_and_suspends_nobody(self, directory, db_session):
        # An account an admin made for a person who never had a role is left alone.
        bob, ann = _add(db_session, "bob"), _add(db_session, "ann")
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False and _reload(db_session, ann).is_disabled is False
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False and _audit(db_session) == []

    def test_a_person_who_lost_the_role_is_suspended_with_an_audit_row(self, directory, db_session):
        bob, ann = _add(db_session, "Bob"), _add(db_session, "ann")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        detail = _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True and _reload(db_session, ann).is_disabled is False
        assert "1 lost theirs, 1 suspended now" in detail
        (actor, entry), = _audit(db_session)
        assert actor == "job:ad-detector" and entry["target"] == "Bob" and entry["is_disabled"] is True
        assert "no role" in entry["reason"]

    def test_monitor_changes_no_account_and_tells_the_admin(self, directory, db_session):
        directory.env.setenv("AD_DETECTOR_MODE", "monitor")
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False and _audit(db_session) == []
        status = ad_detector_roles.status(db_session)
        assert status["waiting"] == ["bob"] and status["suspended"] == []
        row = _row(db_session)
        assert row["state"] == "attention" and any("bob" in line and "still works" in line for line in row["lines"])

    def test_switching_to_enforce_later_suspends_whoever_is_still_without(self, directory, db_session):
        directory.env.setenv("AD_DETECTOR_MODE", "monitor")
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        directory.env.setenv("AD_DETECTOR_MODE", "enforce")
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True

    def test_an_account_an_admin_enables_meanwhile_is_suspended_again(self, directory, db_session):
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        bob = _reload(db_session, bob)
        bob.is_disabled = False
        db_session.add(bob)
        db_session.commit()
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True

    def test_a_service_account_is_never_suspended(self, directory, db_session):
        app = _add(db_session, "bob", is_service_account=True)
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert _reload(db_session, app).is_disabled is False and _audit(db_session) == []

    def test_a_person_no_longer_listed_is_left_as_they_were(self, directory, db_session):
        # Deleted from the directory, or outside the client's scope now: the leaver's logic, not this check's.
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False


class TestWhatCountsAsARole:
    def test_a_person_with_several_roles_keeps_access_while_one_of_them_lets_them_in(self, directory, db_session):
        bob = _add(db_session, "bob")
        both = [*READ, *ADMIN, {"client_id": CLIENT, "name": "reports"}]
        _check(db_session, directory, _entry("bob", both), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", ADMIN), _entry("ann", READ))          # lost read, still an admin
        assert _reload(db_session, bob).is_disabled is False
        _check(db_session, directory, _entry("bob", [{"client_id": CLIENT, "name": "reports"}]), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True                               # none that lets them in

    def test_another_clients_role_and_a_realm_role_of_the_same_name_give_nothing(self, directory, db_session):
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        elsewhere = [{"client_id": "another-app", "name": "read"}, {"client_id": None, "name": "admin"}]
        _check(db_session, directory, _entry("bob", elsewhere), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True

    def test_which_roles_let_a_person_in_is_the_sign_ins_to_say(self, directory, db_session):
        # The site's own lists (keycloak.access_of), a subsidiary's role included: no name is compared here.
        directory.env.setenv("KEYCLOAK_SUBSIDIARY_ROLES", "partner")
        bob = _add(db_session, "bob")
        partner = [{"client_id": CLIENT, "name": "partner"}]
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", partner), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False
        assert "access_of" in inspect.getsource(ad_detector.access_by_roles)
        assert "access_by_roles" in inspect.getsource(ad_detector_roles.access_in)

    def test_the_client_is_the_one_people_sign_in_with(self, directory, db_session):
        directory.env.setenv("KEYCLOAK_CLIENT_ID", "gateway-prod")
        bob = _add(db_session, "bob")
        mine = [{"client_id": "gateway-prod", "name": "read"}]
        _check(db_session, directory, _entry("bob", mine), _entry("ann", mine))
        _check(db_session, directory, _entry("bob", READ), _entry("ann", mine))  # a role of 'llm_gateway' is another client's now
        assert _reload(db_session, bob).is_disabled is True


class TestAnAccountForWhoHasNone:
    """Everybody with a role is read: one who has no account gets one."""

    @pytest.mark.parametrize("mode", ["monitor", "enforce"])
    def test_a_person_with_a_role_and_no_account_gets_one_in_either_mode(self, directory, db_session, mode):
        directory.env.setenv("AD_DETECTOR_MODE", mode)
        bob = _add(db_session, "bob")
        detail = _check(db_session, directory, _entry("bob", READ), _entry("Ann", READ, display_name="Ann Lee", org_code="RD2"),
                        _entry("cy", []), _entry("dee", READ, enabled=False), _entry("eve", None))
        assert _made(db_session) == ["ann"] and "1 account(s) made" in detail
        db_session.expire_all()
        ann = db_session.exec(select(User).where(User.username == "ann")).one()
        assert (ann.display_name, ann.org_code, ann.affiliation, ann.is_disabled) == ("Ann Lee", "RD2", "parent", False)
        assert _reload(db_session, bob).is_disabled is False
        _check(db_session, directory, _entry("bob", READ), _entry("Ann", READ))
        assert _made(db_session) == ["ann"]

    def test_an_account_it_made_is_suspended_like_any_other_when_the_role_goes(self, directory, db_session):
        _check(db_session, directory, _entry("ann", READ), _entry("bob", READ))
        _check(db_session, directory, _entry("ann", []), _entry("bob", READ))
        db_session.expire_all()
        assert db_session.exec(select(User).where(User.username == "ann")).one().is_disabled is True

    def test_a_service_accounts_name_is_never_a_persons(self, directory, db_session):
        app = _add(db_session, "Robot", is_service_account=True)
        _check(db_session, directory, _entry("robot", READ), _entry("ann", READ))
        assert _made(db_session) == ["ann"] and _reload(db_session, app).is_service_account is True

    def test_a_read_that_concluded_nothing_makes_nobody(self, directory, db_session):
        directory.page_size, directory.fail_page = 1, 1
        with pytest.raises(ad_detector.DirectoryError):
            _check(db_session, directory, _entry("ann", READ), _entry("bob", READ))
        assert db_session.exec(select(User)).all() == []


class TestForTheTimeBeing:
    def _suspended(self, directory, db_session, name: str = "bob") -> User:
        person = _add(db_session, name)
        _check(db_session, directory, _entry(name, READ), _entry("ann", READ))
        _check(db_session, directory, _entry(name, []), _entry("ann", READ))
        assert _reload(db_session, person).is_disabled is True
        return person

    def test_the_account_is_enabled_again_when_the_role_is_back(self, directory, db_session):
        bob = self._suspended(directory, db_session)
        assert ad_detector_roles.status(db_session)["suspended"] == ["bob"]
        detail = _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False and "1 enabled again" in detail
        actor, entry = _audit(db_session)[-1]
        assert actor == "job:ad-detector" and entry["is_disabled"] is False and "again" in entry["reason"]
        row = db_session.get(AdDetectorAccess, "guid-bob")
        assert row.suspended_at is None and row.lost_at is None
        assert ad_detector_roles.status(db_session)["suspended"] == []

    def test_it_is_enabled_again_whatever_the_mode_is_by_then(self, directory, db_session):
        bob = self._suspended(directory, db_session)
        directory.env.setenv("AD_DETECTOR_MODE", "monitor")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False

    def test_an_account_an_admin_disabled_before_is_not_this_checks_to_enable(self, directory, db_session):
        bob = _add(db_session, "bob", is_disabled=True)
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True and _audit(db_session) == []

    def test_a_leaver_is_not_enabled_by_a_role_that_is_back(self, directory, db_session):
        from datetime import datetime

        bob = self._suspended(directory, db_session)
        bob = _reload(db_session, bob)
        bob.sso_disabled_at = datetime(2026, 12, 1)  # the leaver's mark, by an event or the hourly check
        db_session.add(bob)
        db_session.commit()
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is True
        # An admin enables a person who comes back, as the leaver's rule says: the suspension is over.
        assert db_session.get(AdDetectorAccess, "guid-bob").suspended_at is None

    def test_a_restart_in_between_loses_nothing(self, directory, db_session):
        # What is suspended is in the database, not in a worker's memory.
        bob = self._suspended(directory, db_session)
        assert db_session.get(AdDetectorAccess, "guid-bob").suspended_at is not None
        _check(db_session, directory, _entry("bob", ADMIN), _entry("ann", READ))
        assert _reload(db_session, bob).is_disabled is False


class TestAReadThatCannotBeReliedOn:
    def _known(self, directory, db_session) -> User:
        bob = _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        return bob

    def test_nobody_with_a_role_at_all_concludes_nothing(self, directory, db_session):
        # The module's client cannot see the gateway's roles: that is not everybody losing theirs.
        bob = self._known(directory, db_session)
        with pytest.raises(ad_detector.DirectoryError) as exc:
            _check(db_session, directory, _entry("bob", []), _entry("ann", []))
        assert "nothing was concluded" in str(exc.value)
        assert _reload(db_session, bob).is_disabled is False
        assert db_session.get(AdDetectorAccess, "guid-bob").has_access is True

    def test_a_person_whose_roles_the_answer_does_not_say_is_not_without_a_role(self, directory, db_session):
        bob = self._known(directory, db_session)
        detail = _check(db_session, directory, _entry("bob", None), _entry("ann", READ),
                        _entry("cy", [], in_scope=False), {"username": "no-guid", "roles": []})
        assert _reload(db_session, bob).is_disabled is False and "3 whose roles were not said" in detail
        assert db_session.get(AdDetectorAccess, "guid-bob").has_access is True
        assert db_session.get(AdDetectorAccess, "guid-cy") is None

    def test_a_page_that_failed_concludes_nothing_and_names_only_the_status(self, directory, db_session):
        bob = self._known(directory, db_session)
        directory.page_size, directory.fail_page = 1, 1
        with pytest.raises(ad_detector.DirectoryError) as exc:
            _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert "500" in str(exc.value) and "the-detectors-own-words" not in str(exc.value)
        assert _reload(db_session, bob).is_disabled is False

    def test_an_answer_with_no_list_or_nobody_in_it_is_a_failed_run(self, directory, db_session, monkeypatch):
        self._known(directory, db_session)
        with pytest.raises(ad_detector.DirectoryError):
            _check(db_session, directory)
        monkeypatch.setattr(ad_detector, "api_call", lambda *a, **k: (200, {"count": 3}))
        with pytest.raises(ad_detector.DirectoryError):
            ad_detector_roles.run(db_session)

    def test_a_failed_run_is_what_the_jobs_record_says(self, directory, db_session):
        self._known(directory, db_session)
        directory.people = [_entry("bob", []), _entry("ann", [])]
        assert scheduler.run_if_due(ad_detector_roles.JOB) == "error"
        db_session.expire_all()
        record = db_session.get(ScheduledJob, ad_detector_roles.JOB_NAME)
        assert record.last_status == "error" and "nothing was concluded" in record.last_detail


class TestTheRead:
    def test_everybody_is_read_page_by_page_as_the_modules_own_client(self, directory, db_session):
        directory.page_size = 2
        people = [_entry(f"p{n}", READ) for n in range(5)]
        detail = _check(db_session, directory, *people)
        token, *pages = directory.seen
        assert b"client_id=llm-gateway-directory" in token.content
        assert [page.url.params.get("cursor") for page in pages] == [None, "2", "4"]
        assert all(page.url.path == "/directory/v1/users" and page.headers["Authorization"] == "Bearer tok-123" for page in pages)
        assert detail.startswith("5 people read, 5 with a role")
        assert len(db_session.exec(select(AdDetectorAccess)).all()) == 5

    def test_it_only_reads_the_detector(self, directory, db_session):
        _check(db_session, directory, _entry("bob", READ))
        assert {request.method for request in directory.seen[1:]} == {"GET"}

    def test_the_detector_is_asked_before_the_database_is_used(self):
        source = inspect.getsource(ad_detector_roles.run)
        assert source.index("read(s)") < source.index("apply(session")

    def test_no_secret_token_or_name_of_a_role_is_in_what_the_job_records(self, directory, db_session):
        _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        detail = _check(db_session, directory, _entry("bob", []), _entry("ann", READ))
        assert "s3cret-value" not in detail and "tok-123" not in detail


class TestWhatTheAdminIsTold:
    def test_off_the_row_says_nothing_of_it(self, directory, db_session):
        directory.env.setenv("AD_DETECTOR_ROLE_CHECK_ENABLED", "")
        assert not any("ole check" in line for line in _row(db_session)["lines"])

    def test_on_without_what_it_needs_is_to_look_at(self, directory, db_session):
        directory.env.setenv("AD_DETECTOR_API_URL", "")
        row = _row(db_session)
        assert row["state"] == "attention" and any("AD_DETECTOR_ROLE_CHECK_ENABLED" in p for p in row["problems"])

    def test_who_is_suspended_is_said_and_is_nothing_to_look_at(self, directory, db_session):
        _add(db_session, "bob")
        _check(db_session, directory, _entry("bob", READ), _entry("ann", READ))
        assert scheduler.run_if_due(ad_detector_roles.JOB) == "ok"
        directory.people = [_entry("bob", []), _entry("ann", READ)]
        ad_detector_roles.run(db_session)
        row = _row(db_session)
        lines = " ".join(row["lines"])
        assert "Role check" in lines and "Suspended while without a role" in lines and "bob" in lines
        assert "last read at" in lines and not any("bob" in problem for problem in row["problems"])
