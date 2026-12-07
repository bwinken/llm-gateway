"""scripts/repair_native_input.py: the input tokens that native vLLM
Messages rows were recorded without (before gateway 0.4.0) are put back,
once, with their cost, and nothing else is touched."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlmodel import select

from app.core.timeutil import LOCAL_TZ, local_today
from app.models.schema import AuditLog, UsageDaily, UsageLog
from tests.test_usage_rollup import _user

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "repair_native_input.py"

# 1.00 in / 2.00 out per 1M, no cache price: what the site runs with.
ROUTING = {
    "native": {"type": "llm", "native_messages": True,
               "input_price_per_1m": 1.0, "output_price_per_1m": 2.0},
    "translated": {"type": "llm", "input_price_per_1m": 1.0, "output_price_per_1m": 2.0},
}


@pytest.fixture()
def repair(monkeypatch):
    spec = importlib.util.spec_from_file_location("repair_native_input", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)   # dataclasses look the module up by name
    spec.loader.exec_module(module)
    # The cache counts "began" five days ago, whatever today is.
    monkeypatch.setattr(module, "FIRST_DAY", local_today() - timedelta(days=5))
    return module


def _utc(day, hour, minute=0) -> datetime:
    """A local time as the naive UTC the table holds."""
    return (datetime(day.year, day.month, day.day, hour, minute, tzinfo=LOCAL_TZ)
            .astimezone(timezone.utc).replace(tzinfo=None))


def _row(session, user, when, *, input_tokens, cached=0, write=0, out=1000, model="native",
         endpoint="/v1/messages", backend="vllm", cost=None) -> None:
    if cost is None:   # as the old version priced it: the short input at the full rate
        cost = (Decimal(input_tokens) * 1 + Decimal(out) * 2) / 1_000_000
    session.add(UsageLog(
        user_id=user.id, model=model, model_type="llm", input_tokens=input_tokens, output_tokens=out,
        cost_usd=cost, endpoint=endpoint, backend=backend, cached_tokens=cached,
        cache_write_tokens=write, created_at=when,
    ))


def _all(session) -> list[UsageLog]:
    session.expire_all()
    return session.exec(select(UsageLog).order_by(UsageLog.id)).all()


@pytest.fixture()
def before_and_after(db_session):
    """Yesterday: the old version until 15:00, then 0.4.0."""
    alice = _user(db_session, "alice")
    day = local_today() - timedelta(days=1)
    # Old version: the input is the uncached part only.
    _row(db_session, alice, _utc(day, 9), input_tokens=25_000, cached=60_000)           # cannot be whole
    _row(db_session, alice, _utc(day, 10), input_tokens=50_000, cached=30_000)          # looks whole, is not
    _row(db_session, alice, _utc(day, 11), input_tokens=5_000, cached=80_000, write=15_000)
    _row(db_session, alice, _utc(day, 12), input_tokens=40_000)                         # no cache counts
    # 0.4.0: the whole prompt, priced whole.
    _row(db_session, alice, _utc(day, 16), input_tokens=100_000, cached=60_000,
         cost=Decimal("0.102000"))
    # Not this script's business.
    _row(db_session, alice, _utc(day, 9), input_tokens=90_000, cached=60_000, model="translated")
    _row(db_session, alice, _utc(day, 9), input_tokens=10_000, cached=60_000, backend="bedrock")
    _row(db_session, alice, _utc(day, 9), input_tokens=90_000, cached=60_000,
         endpoint="/v1/chat/completions")
    db_session.commit()
    return _utc(day, 15)


def _run(repair, session, restart, **kwargs):
    plans = repair.build(session, ROUTING, repair.native_models(ROUTING), restart,
                         collect=True, **kwargs)
    assert repair.check(plans, restart) == []
    repair.apply(session, plans, operator="tester")
    return plans


class TestWhatIsCorrected:
    def test_only_native_messages_models_are_looked_at(self, repair):
        assert repair.native_models(ROUTING) == ["native"]

    def test_the_plan_alone_changes_nothing(self, repair, db_session, before_and_after):
        seen = [(r.input_tokens, r.cost_usd) for r in _all(db_session)]
        (plan,) = repair.build(db_session, ROUTING, ["native"], before_and_after)
        assert (plan.rows, plan.tokens) == (3, 60_000 + 30_000 + 95_000)
        assert [(r.input_tokens, r.cost_usd) for r in _all(db_session)] == seen
        assert db_session.exec(select(AuditLog)).all() == []

    def test_the_cache_counts_go_back_into_the_input(self, repair, db_session, before_and_after):
        _run(repair, db_session, before_and_after)
        rows = _all(db_session)
        assert [r.input_tokens for r in rows[:4]] == [85_000, 80_000, 100_000, 40_000]
        # Output and the cache counts are as they were.
        assert [(r.cached_tokens, r.cache_write_tokens, r.output_tokens) for r in rows[:3]] == [
            (60_000, 0, 1000), (30_000, 0, 1000), (80_000, 15_000, 1000)]

    def test_the_cost_is_what_the_whole_prompt_costs(self, repair, db_session, before_and_after):
        _run(repair, db_session, before_and_after)
        rows = _all(db_session)
        for row in rows[:4]:
            assert row.cost_usd == (Decimal(row.input_tokens) + Decimal(row.output_tokens) * 2) / 1_000_000

    def test_a_cache_price_is_honoured(self, repair, db_session):
        """With a cache price the old version charged the short input at the
        cache rate up to the cache count; the corrected row is priced as
        0.4.0 prices it."""
        routing = {"native": {**ROUTING["native"], "cached_input_price_per_1m": 0.1}}
        alice = _user(db_session, "alice")
        day = local_today() - timedelta(days=1)
        # Old: 25K short input, 60K cached -> all 25K at the cache rate.
        _row(db_session, alice, _utc(day, 9), input_tokens=25_000, cached=60_000,
             cost=(Decimal(25_000) * Decimal("0.1") + Decimal(1000) * 2) / 1_000_000)
        db_session.commit()
        plans = repair.build(db_session, routing, ["native"], _utc(day, 15), collect=True)
        repair.apply(db_session, plans, operator="tester")
        (row,) = _all(db_session)
        assert row.input_tokens == 85_000
        assert row.cost_usd == (Decimal(25_000) * 1 + Decimal(60_000) * Decimal("0.1")
                                + Decimal(1000) * 2) / 1_000_000

    def test_rows_of_the_new_version_and_of_other_paths_are_left_alone(
        self, repair, db_session, before_and_after,
    ):
        seen = [(r.input_tokens, r.cost_usd) for r in _all(db_session)[4:]]
        _run(repair, db_session, before_and_after)
        assert [(r.input_tokens, r.cost_usd) for r in _all(db_session)[4:]] == seen


class TestOnce:
    def test_a_second_run_adds_nothing(self, repair, db_session, before_and_after):
        _run(repair, db_session, before_and_after)
        seen = [(r.input_tokens, r.cost_usd) for r in _all(db_session)]
        (again,) = repair.build(db_session, ROUTING, ["native"], before_and_after, collect=True)
        assert again.rows == 0
        repair.apply(db_session, [again], operator="tester")
        assert [(r.input_tokens, r.cost_usd) for r in _all(db_session)] == seen
        assert len(db_session.exec(select(AuditLog)).all()) == 1

    def test_a_later_cut_off_picks_up_only_what_the_first_left(self, repair, db_session, before_and_after):
        day = local_today() - timedelta(days=1)
        first = repair.build(db_session, ROUTING, ["native"], _utc(day, 10, 30), collect=True)
        repair.apply(db_session, first, operator="tester")
        assert first[0].rows == 2
        (second,) = repair.build(db_session, ROUTING, ["native"], before_and_after, collect=True)
        assert second.rows == 1
        repair.apply(db_session, [second], operator="tester")
        assert [r.input_tokens for r in _all(db_session)[:3]] == [85_000, 80_000, 100_000]

    def test_the_change_is_in_the_audit_log(self, repair, db_session, before_and_after):
        _run(repair, db_session, before_and_after)
        (entry,) = db_session.exec(select(AuditLog)).all()
        assert (entry.actor, entry.method, entry.route) == ("script:tester", "SCRIPT", repair.MARK)
        note = json.loads(entry.detail)
        assert (note["model"], note["rows"], note["input_tokens_added"]) == ("native", 3, 185_000)
        assert Decimal(note["cost_usd_added"]) == Decimal("0.185000")
        assert note["through_utc"] == before_and_after.isoformat()


class TestToday:
    def test_todays_rows_wait_unless_asked_for(self, repair, db_session):
        alice = _user(db_session, "alice")
        today = local_today()
        _row(db_session, alice, _utc(today - timedelta(days=1), 9), input_tokens=25_000, cached=60_000)
        _row(db_session, alice, _utc(today, 0, 1), input_tokens=25_000, cached=60_000)
        db_session.commit()
        restart = _utc(today, 0, 2)
        (plan,) = repair.build(db_session, ROUTING, ["native"], restart, collect=True)
        assert plan.rows == 1
        repair.apply(db_session, [plan], operator="tester")
        assert [r.input_tokens for r in _all(db_session)] == [85_000, 25_000]
        # The next run (after midnight, or when asked for) takes the rest, once.
        (rest,) = repair.build(db_session, ROUTING, ["native"], restart, include_today=True, collect=True)
        assert rest.rows == 1
        repair.apply(db_session, [rest], operator="tester")
        assert [r.input_tokens for r in _all(db_session)] == [85_000, 85_000]


class TestTheCutOffIsChecked:
    def test_a_cut_off_before_the_restart_is_refused(self, repair, db_session, before_and_after):
        """A row with more cache tokens than input after --before: the old
        version was still running then."""
        day = local_today() - timedelta(days=1)
        early = _utc(day, 10, 30)
        plans = repair.build(db_session, ROUTING, ["native"], early)
        (problem,) = repair.check(plans, early)
        assert "later --before" in problem

    def test_a_cut_off_long_after_the_restart_is_refused(self, repair, db_session):
        """Many rows that all look whole after the newest short one, where
        most did not before: they are the new version's."""
        alice = _user(db_session, "alice")
        day = local_today() - timedelta(days=1)
        for minute in range(30):
            _row(db_session, alice, _utc(day, 9, minute), input_tokens=25_000, cached=60_000)
        for minute in range(40):
            _row(db_session, alice, _utc(day, 16, minute), input_tokens=100_000, cached=60_000)
        db_session.commit()
        late = _utc(day, 20)
        plans = repair.build(db_session, ROUTING, ["native"], late)
        (problem,) = repair.check(plans, late)
        assert "a second time" in problem
        assert repair.check(plans, late, trust_before=True) == []
        # At the restart itself there is nothing to object to.
        restart = _utc(day, 15)
        assert repair.check(repair.build(db_session, ROUTING, ["native"], restart), restart) == []

    def test_a_few_whole_looking_rows_before_the_restart_are_not_a_reason(
        self, repair, db_session, before_and_after,
    ):
        plans = repair.build(db_session, ROUTING, ["native"], before_and_after)
        assert repair.check(plans, before_and_after) == []

    def test_a_time_without_an_offset_is_local(self, repair):
        assert repair.parse_when("2026-12-02 18:05") == datetime(2026, 12, 2, 10, 5)
        assert repair.parse_when("2026-12-02T10:05:00+00:00") == datetime(2026, 12, 2, 10, 5)


class TestTheRollupFollows:
    def test_a_rolled_day_gives_the_corrected_numbers_once_re_rolled(
        self, repair, db_session, before_and_after,
    ):
        from app.services import usage_rollup

        today = local_today()
        day = today - timedelta(days=1)
        # A day is rolled 15 minutes after it ended: say it is noon, or this
        # fails whenever it is run in the first minutes after local midnight.
        usage_rollup.advance(db_session, now=datetime(today.year, today.month, today.day, 12, tzinfo=LOCAL_TZ))
        plans = _run(repair, db_session, before_and_after)
        days = sorted({d for plan in plans for d in plan.days})
        assert days == [day]
        usage_rollup.recompute(db_session, days[0], days[-1])
        db_session.expire_all()
        rolled = db_session.exec(
            select(UsageDaily).where(UsageDaily.model == "native", UsageDaily.backend == "vllm",
                                     UsageDaily.endpoint == "/v1/messages")
        ).all()
        assert sum(r.input_tokens for r in rolled) == 85_000 + 80_000 + 100_000 + 40_000 + 100_000
