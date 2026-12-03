"""API keys nobody uses any more (``app/services/unused_keys.py``): the
daily job that finds them and, in ``enforce``, replaces them; what the admin
page, the person's dashboard and ``GET /v1/me`` show of it."""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlmodel import select

from app.models.schema import AuditLog, ScheduledJob, UsageLog, User
from app.services import scheduler, unused_keys
from tests.conftest import auth_header, web_auth_header


def _admin():
    return web_auth_header(sub="admin", scopes=["admin"])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ago(days: float) -> datetime:
    return _now() - timedelta(days=days)


@pytest.fixture()
def env(monkeypatch):
    for name in ("UNUSED_KEY_MODE", "UNUSED_KEY_DAYS", "UNUSED_KEY_MAX_PER_RUN", "UNUSED_KEY_INTERVAL_S",
                 "UNUSED_KEY_MAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNUSED_KEY_MODE", "monitor")
    return monkeypatch


@pytest.fixture()
def enforce(env):
    env.setenv("UNUSED_KEY_MODE", "enforce")
    return env


def _add(db_session, username: str, *, used: float | None = None, issued: float | None = 400, **fields) -> User:
    """An account whose key was last used ``used`` days ago (None: never)
    and issued ``issued`` days ago (None: unknown, as before the tracking)."""
    user = User(
        username=username, api_key=f"sk-{username}",
        api_key_last_used_at=None if used is None else _ago(used),
        **fields,
    )
    db_session.add(user)
    db_session.commit()
    # After the insert: the column's default would fill in a NULL issue date.
    user.api_key_created_at = None if issued is None else _ago(issued)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _reload(db_session, user: User) -> User:
    db_session.expire_all()
    return db_session.get(User, user.id)


def _request(db_session, user: User, days_ago: float, via: int = 0) -> None:
    db_session.add(UsageLog(
        user_id=user.id, model="test-llm", model_type="llm", input_tokens=10, output_tokens=5,
        cost_usd=Decimal("0.01"), endpoint="/v1/chat/completions", via_user_id=via, created_at=_ago(days_ago),
    ))
    db_session.commit()


class TestSettings:
    def test_off_unless_asked_for(self, env):
        env.delenv("UNUSED_KEY_MODE")
        assert unused_keys.settings() == {"mode": "off", "days": 90, "max_per_run": 20, "mail": False}
        assert unused_keys.JOB.interval() == 0.0

    @pytest.mark.parametrize("raw", ["on", "true", "enforced", "block", "1"])
    def test_a_typo_never_turns_it_on(self, env, raw):
        env.setenv("UNUSED_KEY_MODE", raw)
        assert unused_keys.settings()["mode"] == "off"

    def test_the_modes_and_the_pace(self, env):
        env.setenv("UNUSED_KEY_MODE", " Enforce ")
        env.setenv("UNUSED_KEY_DAYS", "180")
        env.setenv("UNUSED_KEY_MAX_PER_RUN", "5")
        assert unused_keys.settings() == {"mode": "enforce", "days": 180, "max_per_run": 5, "mail": False}
        assert unused_keys.JOB.interval() == 86400.0

    @pytest.mark.parametrize("raw", ["9", "0", "-90", "ninety", "29", "90.5"])
    def test_days_that_would_catch_people_on_leave_are_the_default(self, env, raw):
        """A typo (9 for 90) must not replace the keys of everyone who was
        away for two weeks."""
        env.setenv("UNUSED_KEY_DAYS", raw)
        assert unused_keys.settings()["days"] == 90
        assert unused_keys.MIN_DAYS == 30

    @pytest.mark.parametrize("raw,expected", [("on", True), (" True ", True), ("1", True), ("yes", True),
                                              ("", False), ("off", False), ("0", False), ("enabled", False)])
    def test_the_mail_is_off_unless_clearly_switched_on(self, env, raw, expected):
        env.setenv("UNUSED_KEY_MAIL", raw)
        assert unused_keys.settings()["mail"] is expected

    def test_a_cap_that_is_no_number_is_the_default(self, env):
        env.setenv("UNUSED_KEY_MAX_PER_RUN", "many")
        assert unused_keys.settings()["max_per_run"] == 20


class TestWhichKeys:
    def test_unused_is_the_last_use_or_the_issue_of_a_key_never_used(self, db_session, env):
        old = _add(db_session, "old", used=120)
        recent = _add(db_session, "recent", used=10)
        never_old = _add(db_session, "never-old", issued=200)
        never_new = _add(db_session, "never-new", issued=5)
        unknown = _add(db_session, "unknown", issued=None)
        due = {u.username for u in db_session.exec(select(User).where(unused_keys.due_clause())).all()}
        assert due == {"old", "never-old", "unknown"}
        for user, idle in ((old, True), (recent, False), (never_old, True), (never_new, False), (unknown, True)):
            assert unused_keys.is_idle(user) is idle, user.username

    def test_the_number_of_days_is_the_settings(self, db_session, env):
        _add(db_session, "four-months", used=120)
        env.setenv("UNUSED_KEY_DAYS", "180")
        assert db_session.exec(select(User).where(unused_keys.due_clause())).all() == []

    def test_who_is_never_due(self, db_session, env):
        _add(db_session, "bot", used=300, is_service_account=True)
        _add(db_session, "gone", used=300, is_disabled=True)
        assert db_session.exec(select(User).where(unused_keys.due_clause())).all() == []


class TestMonitor:
    def test_nothing_is_changed(self, client, db_session, env):
        bob = _add(db_session, "bob", used=200)
        line = unused_keys.run(db_session)
        assert line == "monitor | 1 keys unused for 90 days or more"
        bob = _reload(db_session, bob)
        assert bob.api_key == "sk-bob" and bob.api_key_replaced_at is None
        assert client.get("/v1/me", headers=auth_header("sk-bob")).status_code == 200
        assert db_session.exec(select(AuditLog)).all() == []

    def test_off_does_nothing(self, db_session, env):
        env.delenv("UNUSED_KEY_MODE")
        _add(db_session, "bob", used=200)
        assert unused_keys.run(db_session) == "off"


class TestEnforce:
    def test_the_old_key_stops_and_the_account_stays(self, client, db_session, enforce):
        bob = _add(db_session, "bob", used=200, daily_limit_usd=42.0, can_use_azure=True)
        alice = _add(db_session, "alice", used=3)
        assert unused_keys.run(db_session) == "enforce | replaced: bob"
        bob = _reload(db_session, bob)
        assert bob.api_key != "sk-bob" and bob.api_key.startswith("sk-")
        assert bob.api_key_replaced_at is not None and bob.api_key_last_used_at is None
        # The account is as it was: not disabled, its limit and access kept.
        assert (bob.is_disabled, bob.daily_limit_usd, bob.can_use_azure) == (False, 42.0, True)
        assert client.get("/v1/me", headers=auth_header("sk-bob")).status_code == 401
        assert client.get("/v1/me", headers=auth_header(bob.api_key)).status_code == 200
        assert _reload(db_session, alice).api_key == "sk-alice"

    def test_the_person_gets_the_new_key_by_signing_in(self, client, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        token = web_auth_header(sub="bob", scopes=["read"])
        answer = client.post("/auth/api-key", headers=token)
        assert answer.status_code == 200
        assert answer.json()["api_key"] == _reload(db_session, bob).api_key != "sk-bob"

    def test_it_is_in_the_audit_log_as_the_job_and_never_holds_a_key(self, client, db_session, enforce, admin_user):
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        [row] = db_session.exec(select(AuditLog)).all()
        assert (row.actor, row.method, row.status) == ("job:unused_keys", "JOB", 200)
        assert row.path == f"/admin/users/{bob.id}"
        detail = json.loads(row.detail)
        assert detail["target"] == "bob" and detail["action"] == "replaced" and detail["never_used"] is False
        assert "sk-bob" not in row.detail and _reload(db_session, bob).api_key not in row.detail
        assert "job:unused_keys" in client.get(f"/admin/users/{bob.id}/detail", headers=_admin()).text

    def test_a_key_it_issued_is_not_replaced_again_until_someone_uses_it(self, db_session, enforce):
        """Nobody holds a copy of a key that was never shown or used: a
        dormant account gets one replacement, not one every 90 days."""
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        first = _reload(db_session, bob)
        key = first.api_key
        # A year passes without anyone using the new key.
        first.api_key_created_at, first.api_key_replaced_at = _ago(365), _ago(365)
        db_session.add(first)
        db_session.commit()
        assert unused_keys.run(db_session) == "enforce | nothing unused"
        assert _reload(db_session, bob).api_key == key
        assert len(db_session.exec(select(AuditLog)).all()) == 1

    def test_once_used_and_abandoned_again_it_is_due_again(self, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        again = _reload(db_session, bob)
        key = again.api_key
        again.api_key_last_used_at = _ago(100)
        db_session.add(again)
        db_session.commit()
        unused_keys.run(db_session)
        assert _reload(db_session, bob).api_key != key

    def test_a_key_the_person_regenerates_is_theirs_not_the_jobs(self, client, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        assert _reload(db_session, bob).api_key_replaced_at is not None
        client.post("/dashboard/refresh-key", headers={**web_auth_header(sub="bob", scopes=["read"]),
                                                       "Accept": "application/json"})
        assert _reload(db_session, bob).api_key_replaced_at is None

    def test_a_service_account_is_never_replaced(self, db_session, enforce):
        bot = _add(db_session, "quarterly-report", used=300, is_service_account=True)
        assert unused_keys.run(db_session) == "enforce | nothing unused"
        assert _reload(db_session, bot).api_key == "sk-quarterly-report"

    def test_a_disabled_account_is_left_alone(self, db_session, enforce):
        gone = _add(db_session, "gone", used=300, is_disabled=True)
        unused_keys.run(db_session)
        assert _reload(db_session, gone).api_key == "sk-gone"

    def test_the_backlog_is_worked_through_the_longest_unused_first(self, db_session, enforce):
        """Switching it on finds every key ever abandoned. That is a
        backlog, not a mistake: a few a run, not all at once and not none."""
        enforce.setenv("UNUSED_KEY_MAX_PER_RUN", "2")
        users = [_add(db_session, f"u{i}", used=100 + i * 10) for i in range(5)]   # u4 is the longest unused
        _add(db_session, "u-unknown", issued=None)                                  # no date at all: first
        line = unused_keys.run(db_session)
        assert line == "enforce | replaced: u-unknown, u4 | 4 more at the next run"
        assert [_reload(db_session, u).api_key == f"sk-{u.username}" for u in users] == [True, True, True, True, False]
        assert unused_keys.run(db_session) == "enforce | replaced: u3, u2 | 2 more at the next run"
        assert unused_keys.run(db_session) == "enforce | replaced: u1, u0"
        assert unused_keys.run(db_session) == "enforce | nothing unused"

    def test_a_cap_of_zero_replaces_nobody(self, db_session, enforce):
        enforce.setenv("UNUSED_KEY_MAX_PER_RUN", "0")
        bob = _add(db_session, "bob", used=200)
        assert unused_keys.run(db_session) == "enforce | 1 more at the next run"
        assert _reload(db_session, bob).api_key == "sk-bob"


class TestTheUsageRecordIsBelieved:
    """The last-use stamp is written beside the request and fails quietly.
    A key the stamp calls unused while the account has requests of its own
    key on record is in use, and is never replaced."""

    def test_an_account_with_requests_in_the_period_keeps_its_key(self, client, db_session, enforce, admin_user):
        bob = _add(db_session, "bob", used=200)
        _request(db_session, bob, days_ago=5)
        line = unused_keys.run(db_session)
        assert line.startswith(unused_keys.ATTENTION) and "bob" in line and "not replaced" in line
        assert _reload(db_session, bob).api_key == "sk-bob"
        assert db_session.exec(select(AuditLog)).all() == []

    def test_requests_before_the_period_do_not_count(self, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        _request(db_session, bob, days_ago=150)
        assert unused_keys.run(db_session) == "enforce | replaced: bob"

    def test_what_an_application_sent_for_the_person_is_not_their_keys_use(self, db_session, enforce):
        """Usage through ``X-On-Behalf-Of`` is the person's bill, sent with
        the application's key: their own key is still unused."""
        app = _add(db_session, "chat-app", used=1, is_service_account=True)
        bob = _add(db_session, "bob", used=200)
        _request(db_session, bob, days_ago=5, via=app.id)
        assert unused_keys.run(db_session) == "enforce | replaced: bob"

    def test_the_same_once_the_days_are_rolled_up(self, db_session, enforce):
        from app.services import usage_rollup

        bob = _add(db_session, "bob", used=200)
        _request(db_session, bob, days_ago=5)
        assert usage_rollup.advance(db_session)
        assert _reload(db_session, bob).api_key == "sk-bob"
        unused_keys.run(db_session)
        assert _reload(db_session, bob).api_key == "sk-bob"

    def test_the_admin_is_told_the_two_disagree(self, client, db_session, enforce, admin_user):
        bob = _add(db_session, "bob", used=200)
        _request(db_session, bob, days_ago=5)
        assert scheduler.run_if_due(unused_keys.JOB) == "ok"
        page = client.get("/admin", headers=_admin()).text
        assert "unused-key check: 1 to read" in page
        block = page[page.index('id="idleKeysAttention"'):]
        assert "data-idle-keys-note" in block and "last-use stamp may not be written" in block


class TestJob:
    def test_the_lifespan_starts_it(self):
        import app.main

        assert "unused_keys.JOB" in inspect.getsource(app.main.lifespan)

    def test_a_run_is_recorded(self, db_session, enforce):
        _add(db_session, "bob", used=200)
        assert scheduler.run_if_due(unused_keys.JOB) == "ok"
        db_session.expire_all()
        row = db_session.get(ScheduledJob, "unused_keys")
        assert row.last_status == "ok" and row.last_detail == "enforce | replaced: bob"
        # Claimed for the day: a second worker does not run it again.
        assert scheduler.run_if_due(unused_keys.JOB) is None

    def test_nothing_of_it_is_on_the_request_path(self):
        from app.core import deps
        from app.routers import v1_api

        for module in (deps, v1_api):
            assert "unused_keys" not in inspect.getsource(module)


class TestAdminPage:
    def test_nothing_is_shown_while_it_is_off(self, client, db_session, admin_user, env):
        env.delenv("UNUSED_KEY_MODE")
        _add(db_session, "bob", used=200)
        assert 'id="idleKeysAttention"' not in client.get("/admin", headers=_admin()).text

    def test_the_keys_are_listed_people_and_service_accounts_apart(self, client, db_session, admin_user, env):
        bob = _add(db_session, "bob", used=200, org_code="RD1")
        carol = _add(db_session, "carol", issued=300)
        bot = _add(db_session, "quarterly-report", used=300, is_service_account=True)
        _add(db_session, "busy", used=1)
        page = client.get("/admin", headers=_admin()).text
        assert "2 unused API keys" in page and "1 unused service account key" in page
        block = page[page.index('id="idleKeysAttention"'):]
        block = block[:block.index("</details>")]
        people = block[block.index("data-idle-keys-people"):block.index("data-idle-keys-services")]
        assert f'data-um-detail="{bob.id}"' in people and "(RD1)" in people and "last used" in people
        assert f'data-um-detail="{carol.id}"' in people and "never used" in people
        assert f'data-um-detail="{bot.id}"' not in people
        assert f'data-um-detail="{bot.id}"' in block[block.index("data-idle-keys-services"):]
        assert "Monitoring only" in block and "busy" not in block
        assert 'href="/admin?status=key_due#users"' in block
        assert 'href="/admin/guide#account-unused-key"' in block

    def test_it_names_a_few_and_counts_all(self, client, db_session, admin_user, env):
        for i in range(unused_keys.LIST_LIMIT + 3):
            _add(db_session, f"u{i:02d}", used=200 + i)
        page = client.get("/admin", headers=_admin()).text
        assert f"{unused_keys.LIST_LIMIT + 3} unused API keys" in page
        block = page[page.index('id="idleKeysAttention"'):]
        assert block.count("data-um-detail=") >= unused_keys.LIST_LIMIT and "and 3 more" in block

    def test_enforce_says_what_it_will_do_and_clears_itself(self, client, db_session, admin_user, enforce):
        _add(db_session, "bob", used=200)
        page = client.get("/admin", headers=_admin()).text
        assert "replaces people's keys itself, at most 20 a day" in page[page.index('id="idleKeysAttention"'):]
        unused_keys.run(db_session)
        assert 'id="idleKeysAttention"' not in client.get("/admin", headers=_admin()).text

    def test_the_list_can_be_dismissed_until_it_changes(self, client, db_session, admin_user, env):
        """An admin can hide the block in their browser (Dismiss); it is kept
        as what the block said, so it comes back once the list changes.
        Nothing is stored on the server for it."""
        import re

        def block_and_sig():
            page = client.get("/admin", headers=_admin()).text
            block = page[page.index('id="idleKeysAttention"'):]
            return page, block[:block.index("</details>")], re.search(r'data-dismiss-sig="([^"]*)"', block).group(1)

        _add(db_session, "bob", used=200)
        page, block, first = block_and_sig()
        assert 'data-dismiss="idle-keys"' in block and "data-dismiss-btn" in block and 'data-dismiss-weight="1"' in block
        assert page.count('data-dismiss-chip="idle-keys"') == 1 and "data-dismiss-restore" in page
        assert "bob" in first
        _, _, again = block_and_sig()
        assert again == first                      # the same list: still dismissed
        _add(db_session, "carol", issued=300)
        _, _, changed = block_and_sig()
        assert changed != first and "carol" in changed

    def test_a_run_that_failed_is_said(self, client, db_session, admin_user, env):
        from unittest.mock import patch

        with patch("app.services.unused_keys.reconcile", side_effect=RuntimeError("boom")):
            assert scheduler.run_if_due(unused_keys.JOB) == "error"
        page = client.get("/admin", headers=_admin()).text
        assert "unused-key check not working" in page
        assert "data-idle-keys-problem" in page and "boom" in page

    def test_the_filters_and_the_drawer(self, client, db_session, admin_user, enforce):
        bob = _add(db_session, "bob", used=200)
        _add(db_session, "busy", used=1)
        bot = _add(db_session, "quarterly-report", used=300, is_service_account=True)
        due = client.get("/admin/user-table?kind=users&status=key_due", headers=_admin()).text
        assert "bob" in due and "busy" not in due
        # The filter of people's keys shows no service account; the access review's does.
        assert "quarterly-report" not in client.get(
            "/admin/user-table?kind=apps&status=key_due", headers=_admin()).text
        assert "quarterly-report" in client.get(
            "/admin/user-table?kind=apps&status=stale_key", headers=_admin()).text
        assert "Unused for 90 days or more" in client.get(f"/admin/users/{bot.id}/detail", headers=_admin()).text
        unused_keys.run(db_session)
        drawer = client.get(f"/admin/users/{bob.id}/detail", headers=_admin()).text
        assert "data-ud-key-replaced" in drawer and "had not been used for 90 days" in drawer
        # ... and it is no longer due.
        assert "bob" not in client.get("/admin/user-table?kind=users&status=key_due", headers=_admin()).text

    def test_the_guide_has_its_entry_with_the_value_in_force(self, client, db_session, admin_user, enforce):
        enforce.setenv("UNUSED_KEY_DAYS", "120")
        page = client.get("/admin/guide", headers=_admin()).text
        assert 'id="account-unused-key"' in page and "enforce · 120 days" in page


class TestWhatThePersonIsTold:
    def _bob(self):
        return web_auth_header(sub="bob", scopes=["read"])

    def test_the_dashboard_says_what_happened_until_the_new_key_is_used(self, client, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        assert 'id="keyReplacedNotice"' not in client.get("/dashboard", headers=self._bob()).text
        unused_keys.run(db_session)
        page = client.get("/dashboard", headers=self._bob()).text
        notice = page[page.index('id="keyReplacedNotice"'):]
        assert "Your API key was replaced on" in notice and "not used for 90 days" in notice
        # The first request with the new key ends the note.
        new = _reload(db_session, bob)
        new.api_key_last_used_at = _now()
        db_session.add(new)
        db_session.commit()
        assert 'id="keyReplacedNotice"' not in client.get("/dashboard", headers=self._bob()).text

    def test_me_says_it_too_and_only_then(self, client, db_session, enforce):
        bob = _add(db_session, "bob", used=200)
        before = client.get("/v1/me", headers=self._bob()).json()["api_key"]
        assert "replaced_at" not in before and "replaced_after_days" not in before
        unused_keys.run(db_session)
        key = client.get("/v1/me", headers=self._bob()).json()["api_key"]
        assert key["replaced_after_days"] == 90 and key["replaced_at"].endswith("+08:00")
        assert key["masked"] != before["masked"] and _reload(db_session, bob).api_key not in json.dumps(key)


# ── The mail about a replacement ──

@pytest.fixture()
def mail_on(monkeypatch):
    from unittest.mock import patch

    from app.services import mailer

    for name, value in (
        ("EXCHANGE_SERVER", "mail.example.test"), ("EXCHANGE_USER", "EX\\svc"), ("EXCHANGE_PASSWORD", "pw"),
        ("EXCHANGE_EMAIL", "noreply@example.test"), ("COMPANY_EMAIL_DOMAIN", "example.test"),
        ("PUBLIC_BASE_URL", "https://gw.example.test/"),
    ):
        monkeypatch.setenv(name, value)
    sent: list[tuple[str, str, str]] = []
    with patch.object(mailer, "_send_sync", side_effect=lambda to, subject, body: sent.append((to, subject, body))):
        yield sent


@pytest.fixture()
def key_mail(enforce, mail_on):
    """Mail is configured and the mail about a replaced key is switched on."""
    enforce.setenv("UNUSED_KEY_MAIL", "on")
    return mail_on


class TestTheMailIsASwitchOfItsOwn:
    """Off by default, like the job (the owner's decision): replacing keys
    and mailing about it are each switched on in ``.env``."""

    def test_replacing_keys_does_not_mail_by_itself(self, db_session, enforce, mail_on):
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        assert unused_keys.run(db_session) == "enforce | replaced: bob"
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and mail_on == []
        assert unused_keys.mail_due(db_session) == []
        # The dashboard's note is there either way.
        assert unused_keys.replaced_for(_reload(db_session, bob)) is not None

    def test_switched_on_later_it_tells_those_replaced_in_the_last_days(self, db_session, enforce, mail_on):
        from app.services import client_mail

        _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        enforce.setenv("UNUSED_KEY_MAIL", "on")
        assert client_mail.run_auto_mail(db_session) == "sent=1 failed=0 waiting=0"
        assert [to for to, _, _ in mail_on] == ["bob@example.test"]

    def test_the_mail_switch_alone_replaces_nothing(self, db_session, env, mail_on):
        from app.services import client_mail

        env.setenv("UNUSED_KEY_MODE", "off")
        env.setenv("UNUSED_KEY_MAIL", "on")
        bob = _add(db_session, "bob", used=200)
        assert unused_keys.run(db_session) == "off"
        assert _reload(db_session, bob).api_key == "sk-bob"
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and mail_on == []


class TestThePersonIsMailed:
    """With ``UNUSED_KEY_MAIL=on`` a person whose key the gateway replaced
    is told by mail, once, through the mail job's batches. It is the one
    mail nobody presses a button for, because the gateway did something
    itself; the switch is the admin's word for all of them."""

    def _log(self, db_session):
        from app.models.schema import ClientMailLog

        return db_session.exec(select(ClientMailLog).order_by(ClientMailLog.id)).all()

    def test_one_mail_without_the_key_and_it_is_in_the_mail_log(self, db_session, key_mail):
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        assert key_mail == []                                   # the job replaces; the mail job mails
        assert client_mail.run_auto_mail(db_session) == "sent=1 failed=0 waiting=0"
        [(to, subject, body)] = key_mail
        assert to == "bob@example.test" and "Your API key was replaced" in subject
        assert "not been used for 90 days" in body and "Nothing else about your account changed" in body
        assert 'href="https://gw.example.test/dashboard"' in body and "My API Key" in body
        # A key is never in a mail: not the old one, not the new one.
        assert "sk-bob" not in body and _reload(db_session, bob).api_key not in body
        [row] = self._log(db_session)
        assert (row.username, row.address, row.kind, row.ok, row.rule_ids) == (
            "bob", "bob@example.test", "key_replaced", True, "unused-key")
        # Once: the next runs send nothing more.
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0"
        assert len(key_mail) == 1 and _reload(db_session, bob).api_key_replaced_mailed_at is not None

    def test_once_replaced_and_mailed_the_person_is_off_the_admins_list(self, client, db_session, admin_user, key_mail):
        """The admin is not asked to look at a key the gateway already
        replaced: the person is off *Needs attention* until the new key has
        been used and, one day, left unused again."""
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        assert 'id="idleKeysAttention"' in client.get("/admin", headers=_admin()).text
        unused_keys.run(db_session)
        assert client_mail.run_auto_mail(db_session) == "sent=1 failed=0 waiting=0"
        assert _reload(db_session, bob).api_key_replaced_mailed_at is not None
        page = client.get("/admin", headers=_admin()).text
        assert 'id="idleKeysAttention"' not in page and "unused API key" not in page

    def test_monitoring_mails_nobody(self, db_session, env, mail_on):
        from app.services import client_mail

        env.setenv("UNUSED_KEY_MAIL", "on")
        _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and mail_on == []

    def test_no_mail_once_the_new_key_is_in_use_or_was_regenerated(self, client, db_session, key_mail):
        from app.services import client_mail

        bob, carol = _add(db_session, "bob", used=200), _add(db_session, "carol", used=200)
        unused_keys.run(db_session)
        used = _reload(db_session, bob)
        used.api_key_last_used_at = _now()                     # found it on the dashboard already
        db_session.add(used)
        db_session.commit()
        client.post("/dashboard/refresh-key", headers={**web_auth_header(sub="carol", scopes=["read"]),
                                                       "Accept": "application/json"})
        assert _reload(db_session, carol).api_key_replaced_at is None
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and key_mail == []

    def test_a_disabled_account_is_not_mailed(self, db_session, key_mail):
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        gone = _reload(db_session, bob)
        gone.is_disabled = True
        db_session.add(gone)
        db_session.commit()
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and key_mail == []

    def test_a_failed_send_is_logged_and_tried_again_later(self, db_session, key_mail):
        from unittest.mock import patch

        from app.services import client_mail, mailer

        _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        start = _now()
        with patch.object(mailer, "_send_sync", side_effect=RuntimeError("mailbox server down")):
            assert client_mail.run_auto_mail(db_session, start) == "sent=0 failed=1 waiting=0"
        [failed] = self._log(db_session)
        assert failed.ok is False and failed.kind == "key_replaced" and failed.error
        # Not straight away ...
        assert client_mail.run_auto_mail(db_session, start + timedelta(minutes=10)) == "sent=0 failed=0 waiting=0"
        # ... but once the retry time has passed.
        later = start + timedelta(seconds=client_mail.MAIL_RETRY_S + 60)
        assert client_mail.run_auto_mail(db_session, later) == "sent=1 failed=0 waiting=0"
        assert [to for to, _, _ in key_mail] == ["bob@example.test"]
        assert [row.ok for row in self._log(db_session)] == [False, True]

    def test_old_news_is_not_mailed(self, db_session, key_mail):
        """Mail was not configured when the key was replaced. Weeks later
        the dashboard's note is what tells the person, not a mail."""
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        old = _reload(db_session, bob)
        old.api_key_replaced_at = _ago(unused_keys.MAIL_WINDOW_DAYS + 1)
        db_session.add(old)
        db_session.commit()
        assert client_mail.run_auto_mail(db_session) == "sent=0 failed=0 waiting=0" and key_mail == []
        assert unused_keys.replaced_for(_reload(db_session, bob)) is not None   # the dashboard still says so

    def test_without_mail_configured_nothing_is_sent_and_the_key_is_still_replaced(self, db_session, enforce):
        from app.services import client_mail

        bob = _add(db_session, "bob", used=200)
        assert unused_keys.run(db_session) == "enforce | replaced: bob"
        assert client_mail.run_auto_mail(db_session) == "mail not configured"
        assert _reload(db_session, bob).api_key_replaced_mailed_at is None

    def test_it_goes_out_at_the_mail_pace_not_as_a_burst(self, db_session, key_mail, monkeypatch):
        from app.services import client_mail

        monkeypatch.setenv("CLIENT_RULE_MAIL_BATCH", "2")
        for name in ("u1", "u2", "u3"):
            _add(db_session, name, used=200)
        unused_keys.run(db_session)
        assert client_mail.run_auto_mail(db_session) == "sent=2 failed=0 waiting=1"
        assert client_mail.run_auto_mail(db_session) == "sent=1 failed=0 waiting=0"
        assert sorted(to for to, _, _ in key_mail) == ["u1@example.test", "u2@example.test", "u3@example.test"]

    def test_two_senders_mail_one_person_once(self, db_session, key_mail):
        bob = _add(db_session, "bob", used=200)
        unused_keys.run(db_session)
        [waiting] = unused_keys.mail_due(db_session)
        before = waiting.api_key_replaced_mail_attempted_at
        assert unused_keys.claim_mail(db_session, bob.id, before, _now()) is True
        assert unused_keys.claim_mail(db_session, bob.id, before, _now()) is False

    def test_what_a_person_typed_as_their_name_is_escaped(self):
        from app.services import client_mail

        _, body = client_mail.render_key_replaced("<b>bob</b>", _now(), 90)
        assert "<b>bob</b>" not in body and "&lt;b&gt;bob&lt;/b&gt;" in body

    def test_the_sending_is_the_mail_modules(self):
        """Every send path is ``client_mail.send_due``: the job says who is
        waiting and never sends, so the mail pace holds for this mail too."""
        import ast
        from pathlib import Path

        services = Path(unused_keys.__file__).parent

        def imports(name: str) -> set[str]:
            tree = ast.parse((services / f"{name}.py").read_text(encoding="utf-8"))
            return {
                alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
                and node.module.startswith("app.services") for alias in node.names
            } | {
                node.module.rsplit(".", 1)[-1] for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.services.")
            }

        assert "audit" in imports("unused_keys")                    # the walk does find imports
        assert not imports("unused_keys") & {"client_mail", "mailer", "client_rules"}
        assert "unused_keys" in imports("client_mail")
