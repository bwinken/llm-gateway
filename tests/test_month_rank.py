"""An account's place this month among the people with usage
(``stats.get_month_rank``): on the dashboard's *This month* card and as
``month.rank`` in ``GET /v1/usage``. Its own place only: a rank, not a
leaderboard (the owner's decision)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from sqlmodel import Session

from app.models.schema import UsageLog, User
from app.services import stats
from tests.conftest import auth_header, earlier_today, no_nulls, web_auth_header


def _person(db_session: Session, name: str, **fields) -> User:
    user = User(username=name, api_key=f"sk-{name}", daily_limit_usd=100.0, **fields)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _use(db_session: Session, user: User, cost: str, tokens: int, **fields) -> None:
    """One request of ``tokens`` input + output tokens, today unless told otherwise."""
    fields = {"created_at": earlier_today(), "model": "test-llm", "backend": "vllm", **fields}
    db_session.add(UsageLog(
        user_id=user.id, model_type="llm", input_tokens=tokens - 10, output_tokens=10,
        cost_usd=Decimal(cost), endpoint="/v1/chat/completions", **fields,
    ))
    db_session.commit()


def _rank(client, api_key: str = "sk-testkey123") -> dict | None:
    resp = client.get("/v1/usage", headers=auth_header(api_key))
    assert resp.status_code == 200, resp.text
    assert no_nulls(resp.json())
    stats.reset_rank_cache()  # each read of a test stands on the rows as they are
    return resp.json()["month"].get("rank")


class TestThePlace:
    def test_by_cost_and_by_tokens_are_two_orders(self, client, db_session, test_user):
        ann, bob = _person(db_session, "ann"), _person(db_session, "bob")
        _use(db_session, ann, "9", 1_000)        # the most money, the fewest tokens
        _use(db_session, test_user, "5", 50_000)
        _use(db_session, bob, "1", 900_000)      # the least money, the most tokens
        assert _rank(client) == {"by_cost": 2, "by_tokens": 2, "of": 3}
        assert _rank(client, "sk-ann") == {"by_cost": 1, "by_tokens": 3, "of": 3}
        assert _rank(client, "sk-bob") == {"by_cost": 3, "by_tokens": 1, "of": 3}

    def test_tokens_are_input_and_output_together(self, client, db_session, test_user):
        ann = _person(db_session, "ann")
        db_session.add(UsageLog(
            user_id=ann.id, model="test-llm", model_type="llm", input_tokens=100, output_tokens=5_000,
            cost_usd=Decimal("1"), endpoint="/v1/chat/completions", backend="vllm", created_at=earlier_today(),
        ))
        _use(db_session, test_user, "1", 4_000)   # more input than ann, fewer tokens in all
        assert _rank(client)["by_tokens"] == 2

    def test_the_same_figure_is_the_same_place(self, client, db_session, test_user):
        ann, bob = _person(db_session, "ann"), _person(db_session, "bob")
        for user in (ann, test_user):
            _use(db_session, user, "4", 2_000)
        _use(db_session, bob, "1", 500)
        assert _rank(client) == _rank(client, "sk-ann") == {"by_cost": 1, "by_tokens": 1, "of": 3}
        assert _rank(client, "sk-bob") == {"by_cost": 3, "by_tokens": 3, "of": 3}

    def test_alone_is_first_of_one(self, client, db_session, test_user):
        _use(db_session, test_user, "0.01", 100)
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 1}

    def test_the_month_is_the_local_month(self, client, db_session, test_user):
        from app.core.timeutil import local_day_start_utc_of, local_month_start

        ann = _person(db_session, "ann")
        last_month = local_day_start_utc_of(local_month_start()) - timedelta(hours=1)
        _use(db_session, ann, "500", 9_000_000, created_at=last_month)
        _use(db_session, test_user, "1", 100)
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 1}
        assert _rank(client, "sk-ann") is None

    def test_what_an_application_sent_for_a_person_is_the_persons(self, client, db_session, test_user):
        ann = _person(db_session, "ann")
        app = _person(db_session, "portal", is_service_account=True, acts_for_users=True)
        _use(db_session, ann, "3", 1_000)
        _use(db_session, test_user, "1", 500)
        _use(db_session, test_user, "5", 5_000, via_user_id=app.id)
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 2}


class TestWhoIsRanked:
    def test_no_usage_this_month_is_no_rank(self, client, db_session, test_user):
        _use(db_session, _person(db_session, "ann"), "3", 1_000)
        body = client.get("/v1/usage", headers=auth_header()).json()
        assert "rank" not in body["month"] and no_nulls(body)

    def test_a_service_account_is_not_ranked_and_takes_no_place(self, client, db_session, test_user):
        app = _person(db_session, "etl", is_service_account=True)
        _use(db_session, app, "900", 90_000_000)
        _use(db_session, test_user, "1", 100)
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 1}
        assert _rank(client, "sk-etl") is None

    def test_a_deleted_accounts_usage_takes_no_place(self, client, db_session, test_user):
        # Usage is kept when an account is deleted: ids with no account.
        db_session.add(UsageLog(
            user_id=987654, model="test-llm", model_type="llm", input_tokens=10**7, output_tokens=10,
            cost_usd=Decimal("800"), endpoint="/v1/chat/completions", backend="vllm", created_at=earlier_today(),
        ))
        _use(db_session, test_user, "1", 100)
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 1}

    def test_it_counts_a_backend_the_account_no_longer_has(self, client, db_session, test_user):
        # The month's rows leave a revoked cloud backend out; the rank is
        # of everything the account used, as the daily budget counts it.
        ann = _person(db_session, "ann")
        _use(db_session, ann, "3", 1_000)
        _use(db_session, test_user, "5", 5_000, backend="azure", model="azure-gpt-4")
        test_user.can_use_azure = False
        db_session.add(test_user)
        db_session.commit()
        assert _rank(client) == {"by_cost": 1, "by_tokens": 1, "of": 2}


class TestItSaysNothingOfAnyoneElse:
    def test_the_answer_names_nobody_and_holds_no_other_figure(self, client, db_session, test_user):
        ann = _person(db_session, "ann", display_name="Ann Lee")
        _use(db_session, ann, "777.25", 123_456)
        _use(db_session, test_user, "1", 100)
        for headers in (auth_header(), web_auth_header(sub="testuser", scopes=["read"])):
            text = client.get("/v1/usage", headers=headers).text
            assert '"rank":{"by_cost":2,"by_tokens":2,"of":2}' in text.replace(" ", "")
            assert "ann" not in text.lower() and "777" not in text and "123456" not in text
        page = client.get("/dashboard", headers=web_auth_header(sub="testuser", scopes=["read"])).text
        assert "Ann Lee" not in page and "777.25" not in page

    def test_both_sign_ins_get_the_same(self, client, db_session, test_user):
        _use(db_session, test_user, "1", 100)
        by_key = client.get("/v1/usage", headers=auth_header()).json()
        signed_in = client.get("/v1/usage", headers=web_auth_header(sub="testuser", scopes=["read"])).json()
        assert by_key["month"]["rank"] == signed_in["month"]["rank"] == {"by_cost": 1, "by_tokens": 1, "of": 1}


class TestHowItIsRead:
    def test_same_numbers_once_rolled_up(self, client, db_session, test_user):
        from app.services import usage_rollup

        ann, bob = _person(db_session, "ann"), _person(db_session, "bob")
        old = datetime.now(timezone.utc) - timedelta(days=2)
        if old.astimezone(timezone(timedelta(hours=8))).month != datetime.now(timezone(timedelta(hours=8))).month:
            old = earlier_today()   # the 1st or 2nd: two days ago was last month
        _use(db_session, ann, "6", 3_000, created_at=old)
        _use(db_session, bob, "2", 9_000, created_at=old)
        _use(db_session, test_user, "1", 1_000, created_at=old)
        _use(db_session, test_user, "3", 100)
        before = [_rank(client, key) for key in ("sk-testkey123", "sk-ann", "sk-bob")]
        assert before[0] == {"by_cost": 2, "by_tokens": 3, "of": 3}
        usage_rollup.advance(db_session, now=datetime.now(timezone.utc))
        assert [_rank(client, key) for key in ("sk-testkey123", "sk-ann", "sk-bob")] == before

    def test_every_accounts_month_is_not_read_per_request(self, client, db_session, test_user):
        ann = _person(db_session, "ann")
        _use(db_session, test_user, "1", 100)
        with patch("app.services.stats.get_monthly_all_users_usage",
                   wraps=stats.get_monthly_all_users_usage) as read:
            for _ in range(3):
                first = client.get("/v1/usage", headers=auth_header()).json()["month"]["rank"]
            client.get("/dashboard", headers=web_auth_header(sub="testuser", scopes=["read"]))
            assert read.call_count == 1
            # What happened since is seen when the standings are read again.
            _use(db_session, ann, "9", 9_000)
            assert client.get("/v1/usage", headers=auth_header()).json()["month"]["rank"] == first
            with patch("app.services.stats.time.monotonic", return_value=stats.time.monotonic() + stats.RANK_TTL_S):
                again = client.get("/v1/usage", headers=auth_header()).json()["month"]["rank"]
            assert read.call_count == 2
        assert first == {"by_cost": 1, "by_tokens": 1, "of": 1}
        assert again == {"by_cost": 2, "by_tokens": 2, "of": 2}

    def test_last_months_standings_are_not_this_months(self, db_session, test_user):
        _use(db_session, test_user, "1", 100)
        assert stats.get_month_rank(db_session, test_user)
        stats._standings["month"] -= timedelta(days=31)   # read last month, within the time kept
        with patch("app.services.stats.get_monthly_all_users_usage", return_value={}) as read:
            assert stats.get_month_rank(db_session, test_user) == {}
        assert read.call_count == 1

    def test_while_one_thread_reads_the_others_are_answered_from_what_is_at_hand(self, db_session, test_user):
        _use(db_session, test_user, "1", 100)
        first = stats.get_month_rank(db_session, test_user)
        stats._standings["at"] -= stats.RANK_TTL_S          # due to be read again
        assert stats._standings_refresh.acquire(blocking=False)   # another thread is at it
        try:
            with patch("app.services.stats.get_monthly_all_users_usage") as read:
                assert stats.get_month_rank(db_session, test_user) == first
            assert read.call_count == 0
        finally:
            stats._standings_refresh.release()

    def test_the_description_states_the_codes_minutes(self, client):
        usage = client.get("/openapi.json").json()["paths"]["/v1/usage"]["get"]["description"]
        assert stats.RANK_TTL_S == 300 and "up to 5 minutes behind" in usage
        assert "`month.rank`" in usage


class TestOnTheDashboard:
    def _tile(self, client) -> str:
        body = client.get("/dashboard", headers=web_auth_header(sub="testuser", scopes=["read"])).text
        if 'id="month-rank"' not in body:
            return ""
        tile = body[body.index('id="month-rank"'):]
        end = tile.index('id="month-cache"') if 'id="month-cache"' in tile else tile.index('id="dashPanels"')
        return " ".join(tile[:end].split())

    def test_the_this_month_card_says_it(self, client, db_session, test_user):
        ann, bob = _person(db_session, "ann"), _person(db_session, "bob")
        _use(db_session, ann, "9", 1_000)
        _use(db_session, test_user, "5", 50_000)
        _use(db_session, bob, "1", 900_000)
        _use(db_session, _person(db_session, "cat"), "0.5", 100)
        tile = self._tile(client)
        assert "Your rank this month" in tile and "of 4 people</span>" in tile
        assert '<span class="gw-rank-big" data-rank="cost">#2</span>' in tile
        assert '<span class="gw-rank-big" data-rank="tokens">#2</span>' in tile
        assert "Up to 5 minutes behind" in tile

    def test_one_person_is_a_person(self, client, db_session, test_user):
        _use(db_session, test_user, "5", 50_000)
        assert "of 1 person</span>" in self._tile(client)

    def test_nothing_without_usage_this_month(self, client, db_session, test_user):
        _use(db_session, _person(db_session, "ann"), "9", 1_000)
        assert self._tile(client) == ""
