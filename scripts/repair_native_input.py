#!/usr/bin/env python3
"""Put back the input tokens that native vLLM Messages rows were recorded without.

Between the day the prompt-cache counts were first recorded (2026-12-01) and
the restart onto gateway 0.4.0, a request on vLLM's native ``/v1/messages``
(a ``[models.*]`` entry with ``native_messages = true``, the server started
with ``--enable-prompt-tokens-details``) was written to ``usage_logs`` with
``input_tokens`` = the uncached part of the prompt only, and priced from it.
0.4.0 records the whole prompt; this script corrects the rows written before.

Per row, in ``usage_logs``:

    input_tokens += cached_tokens + cache_write_tokens
    cost_usd     += what the gateway would charge for the corrected row
                    minus what it would charge for the row as it is,
                    at the prices in config.toml now (billing's own formula)

Nothing else is changed: not the output, not the cache counts, not any row
of another backend, endpoint or model. Days already rolled into
``usage_daily`` are re-rolled afterwards. Langfuse is not touched (a
generation that was sent cannot be corrected).

Safe to run twice: each run writes, in the same transaction as its changes,
one ``audit_log`` row per model saying which rows it corrected, and a later
run starts after them. ``audit_log`` is append-only, so that is also the
record that the usage record was changed, by whom and by how much.

The current local day is left out unless ``--include-today``: raising the
cost of today's rows raises today's spend, and an account near its daily
limit would be refused for the rest of the day. Run it again after local
midnight for those rows.

Usage:
    # Dry run (default): what would change, and a hint for --before
    uv run python scripts/repair_native_input.py --before "2026-12-02 18:05"

    # Write it
    uv run python scripts/repair_native_input.py --before "2026-12-02 18:05" --execute

``--before`` is when the gateway was restarted onto 0.4.0
(``systemctl --user show llm-gateway -p ActiveEnterTimestamp``), as
Asia/Taipei local time unless it carries an offset. A row at or after it is
never touched. Too early leaves rows uncorrected (run again with a later
time); too late would add the cache counts to rows that are already whole.
The script refuses both when the rows themselves show it (``check``): 0.4.0
never writes a row with more cache tokens than input, and the old version
wrote them all the time, so the newest such row marks the restart from
below. ``--trust-before`` overrides the second refusal only.

Exit status 0 when done or nothing to do, 1 when refused, 2 when the
re-roll of ``usage_daily`` is still to be done by hand.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sqlalchemy as sa  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.core.timeutil import LOCAL_TZ, local_day_start_utc_of, local_today  # noqa: E402
from app.models.schema import AuditLog, UsageLog  # noqa: E402
from app.services.billing import _calc_cost_breakdown  # noqa: E402

MARK = "script:repair_native_input"
ENDPOINT = "/v1/messages"
BACKEND = "vllm"
# The cache counts are recorded from this local day on (gateway 0.3.0,
# migration b7e2d94c1a30): no earlier row holds any.
FIRST_DAY = date(2026, 12, 1)
_BATCH = 2000
_CENT6 = Decimal("0.000001")


def parse_when(text: str) -> datetime:
    """A time as naive UTC (what ``usage_logs.created_at`` holds). Without
    an offset it is Asia/Taipei local time."""
    when = datetime.fromisoformat(text.strip())
    if when.tzinfo is None:
        when = when.replace(tzinfo=LOCAL_TZ)
    return when.astimezone(timezone.utc).replace(tzinfo=None)


def _local(utc_naive: datetime) -> str:
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def native_models(routing: dict[str, dict[str, Any]]) -> list[str]:
    """The on-prem aliases served on vLLM's native Messages route now."""
    return sorted(alias for alias, route in routing.items() if route.get("native_messages"))


def repaired_through(session: Session) -> dict[str, datetime]:
    """Per model, the time up to which an earlier run corrected its rows."""
    done: dict[str, datetime] = {}
    for detail in session.exec(select(AuditLog.detail).where(AuditLog.route == MARK)).all():
        try:
            note = json.loads(detail)
            model, through = note["model"], datetime.fromisoformat(note["through_utc"])
        except (ValueError, KeyError, TypeError):
            continue
        if model not in done or through > done[model]:
            done[model] = through
    return done


def _rows(model: str, start: datetime, end: datetime):
    return (
        (UsageLog.backend == BACKEND) & (UsageLog.endpoint == ENDPOINT) & (UsageLog.model == model)
        & (UsageLog.created_at >= start) & (UsageLog.created_at < end)
    )


def _short(row) -> int:
    return max(0, row.cached_tokens or 0) + max(0, row.cache_write_tokens or 0)


def cost_delta(route: dict[str, Any], row) -> Decimal:
    """What the corrected row costs more than the row as recorded, by the
    formula that priced it (the short input clamps the cache counts exactly
    as it did then)."""
    args = (row.output_tokens, row.cached_tokens or 0, row.cache_write_tokens or 0)
    after = _calc_cost_breakdown(route, row.model_type, row.input_tokens + _short(row), *args)["total"]
    before = _calc_cost_breakdown(route, row.model_type, row.input_tokens, *args)["total"]
    return (after - before).quantize(_CENT6)


@dataclass
class ModelPlan:
    model: str
    start: datetime
    end: datetime
    rows: int = 0
    tokens: int = 0
    cost: Decimal = Decimal("0")
    accounts: set[int] = field(default_factory=set)
    days: set[date] = field(default_factory=set)
    # Evidence for the cut-off, over every row of the model since FIRST_DAY:
    last_short: datetime | None = None   # newest row that cannot be whole (cache counts > input)
    short_after: int = 0                 # such rows at or after --before
    seen_before: int = 0                 # rows with cache counts up to the newest such row ...
    short_before: int = 0                # ... and how many of them cannot be whole
    gap_rows: int = 0                    # rows with cache counts after it and before --before
    updates: list[dict[str, Any]] = field(default_factory=list)


def plan_model(
    session: Session, model: str, route: dict[str, Any], start: datetime, end: datetime,
    *, before: datetime | None = None, collect: bool = False,
) -> ModelPlan:
    """What a run would change for one model in ``[start, end)``, with what
    the model's rows say about ``before`` (the restart; ``end`` when the
    current day is left out is earlier)."""
    before = before or end
    plan = ModelPlan(model=model, start=start, end=end)
    first = local_day_start_utc_of(FIRST_DAY).replace(tzinfo=None)
    cannot_be_whole = (UsageLog.cached_tokens + UsageLog.cache_write_tokens) > UsageLog.input_tokens
    everything = _rows(model, first, datetime.max)
    plan.last_short = session.exec(
        select(sa.func.max(UsageLog.created_at)).where(everything & cannot_be_whole)
    ).one()
    plan.short_after = session.exec(
        select(sa.func.count()).select_from(UsageLog)
        .where(everything & cannot_be_whole & (UsageLog.created_at >= before))
    ).one() or 0
    if plan.last_short is not None:
        with_cache = everything & ((UsageLog.cached_tokens + UsageLog.cache_write_tokens) > 0)

        def _count(clause) -> int:
            return session.exec(select(sa.func.count()).select_from(UsageLog).where(clause)).one() or 0

        plan.seen_before = _count(with_cache & (UsageLog.created_at <= plan.last_short))
        plan.short_before = _count(with_cache & cannot_be_whole & (UsageLog.created_at <= plan.last_short))
        plan.gap_rows = _count(with_cache & (UsageLog.created_at > plan.last_short)
                               & (UsageLog.created_at < before))
    if start >= end:
        return plan
    last_id = 0
    while True:
        batch = session.exec(
            select(UsageLog.id, UsageLog.user_id, UsageLog.created_at, UsageLog.model_type,
                   UsageLog.input_tokens, UsageLog.output_tokens,
                   UsageLog.cached_tokens, UsageLog.cache_write_tokens)
            .where(_rows(model, start, end)
                   & ((UsageLog.cached_tokens + UsageLog.cache_write_tokens) > 0)
                   & (UsageLog.id > last_id))
            .order_by(UsageLog.id).limit(_BATCH)
        ).all()
        if not batch:
            return plan
        for row in batch:
            last_id = row.id
            add = _short(row)
            if add <= 0:
                continue
            delta = cost_delta(route, row)
            plan.rows += 1
            plan.tokens += add
            plan.cost += delta
            plan.accounts.add(row.user_id)
            plan.days.add(row.created_at.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date())
            if collect:
                plan.updates.append({"row_id": row.id, "input": row.input_tokens + add, "delta": delta})


# A run of whole-looking rows this unlikely under the old version means they
# were written by the new one. Kept loose on purpose: a wrong refusal costs
# one more flag, a wrong pass adds tokens to rows that are already whole.
_UNLIKELY = 1e-3


def too_late(plan: ModelPlan) -> bool:
    """Whether the rows between the newest short row and ``--before`` were
    almost surely written after the restart. Under the old version a share
    ``p`` of the rows with cache counts could not be whole; ``gap_rows`` in
    a row that all could be has the chance ``(1 - p) ** gap_rows``."""
    if not plan.gap_rows or not plan.seen_before:
        return False
    share = plan.short_before / plan.seen_before
    return (1 - share) ** plan.gap_rows < _UNLIKELY


def check(plans: list[ModelPlan], before: datetime, *, trust_before: bool = False) -> list[str]:
    """Why the run is refused: signs that ``--before`` is not the restart."""
    problems = []
    for plan in plans:
        if plan.short_after:
            problems.append(
                f"{plan.model}: {plan.short_after} row(s) at or after --before hold more cache tokens "
                f"than input (the newest at {_local(plan.last_short)} local). 0.4.0 never writes such a "
                f"row, so the gateway was still on the old version then: give a later --before, or the "
                f"restart has not happened."
            )
        elif not trust_before and too_late(plan):
            problems.append(
                f"{plan.model}: the newest row with more cache tokens than input is at "
                f"{_local(plan.last_short)} local, and the {plan.gap_rows:,} row(s) with cache counts "
                f"after it and before --before all look whole, where {plan.short_before:,} of "
                f"{plan.seen_before:,} did not until then. They were almost surely written by 0.4.0, and "
                f"correcting them would add their cache tokens a second time: give the restart's time as "
                f"--before (it is shortly after {_local(plan.last_short)}), or pass --trust-before if the "
                f"time is right."
            )
    return problems


def apply(session: Session, plans: list[ModelPlan], *, operator: str) -> None:
    """Write every plan and its mark in one transaction."""
    if session.get_bind().dialect.name == "postgresql":
        session.exec(sa.text("SET LOCAL lock_timeout = '5s'"))
    table = UsageLog.__table__
    statement = (
        sa.update(table).where(table.c.id == sa.bindparam("row_id"))
        .values(input_tokens=sa.bindparam("input"),
                cost_usd=table.c.cost_usd + sa.bindparam("delta", type_=table.c.cost_usd.type))
    )
    for plan in plans:
        if not plan.rows:
            continue
        for at in range(0, len(plan.updates), _BATCH):
            session.connection().execute(statement, plan.updates[at:at + _BATCH])
        session.add(AuditLog(
            actor=f"script:{operator}", method="SCRIPT", route=MARK, path="usage_logs", status=200,
            detail=json.dumps({
                "model": plan.model, "from_utc": plan.start.isoformat(),
                "through_utc": plan.end.isoformat(), "rows": plan.rows,
                "input_tokens_added": plan.tokens, "cost_usd_added": str(plan.cost),
                "accounts": len(plan.accounts),
                "what": "input_tokens += cached_tokens + cache_write_tokens on native vLLM "
                        "Messages rows recorded before gateway 0.4.0",
            }),
        ))
    session.commit()


def build(
    session: Session, routing: dict[str, dict[str, Any]], models: list[str], before: datetime,
    *, include_today: bool = False, collect: bool = False,
) -> list[ModelPlan]:
    """One plan per model: from where an earlier run stopped (or the first
    day the cache counts were recorded) up to ``before``, the current local
    day left out unless asked for."""
    first = local_day_start_utc_of(FIRST_DAY).replace(tzinfo=None)
    end = before
    if not include_today:
        end = min(end, local_day_start_utc_of(local_today()).replace(tzinfo=None))
    done = repaired_through(session)
    return [
        plan_model(session, model, routing.get(model) or {}, max(first, done.get(model, first)), end,
                   before=before, collect=collect)
        for model in models
    ]


def _report(plans: list[ModelPlan], before: datetime, include_today: bool) -> None:
    print(f"[repair] rows before {_local(before)} local ({before.isoformat()} UTC), "
          f"backend {BACKEND}, endpoint {ENDPOINT}")
    for plan in plans:
        print(f"  {plan.model}")
        if plan.start > local_day_start_utc_of(FIRST_DAY).replace(tzinfo=None):
            print(f"    already corrected through {_local(plan.start)} local by an earlier run")
        print(f"    rows to correct:     {plan.rows:,} of {len(plan.accounts):,} account(s)")
        print(f"    input tokens to add: {plan.tokens:,}")
        print(f"    cost to add:         ${plan.cost:,.6f}")
        if plan.days:
            print(f"    local days:          {min(plan.days)} .. {max(plan.days)}")
        if plan.last_short is not None:
            print(f"    newest row that cannot be whole (cache > input): {_local(plan.last_short)} local"
                  f"  <- the restart was after this")
            print(f"    rows with cache counts after it, before --before: {plan.gap_rows:,}"
                  f"  <- about 0 when --before is the restart")
    if not include_today:
        print(f"[repair] today ({local_today()}) is left out: correcting it raises today's spend and can "
              f"put an account over its daily limit. Run again after local midnight, or pass --include-today.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Correct the input tokens of native vLLM Messages rows recorded before gateway 0.4.0.")
    parser.add_argument("--before", required=True,
                        help="When the gateway was restarted onto 0.4.0: 'YYYY-MM-DD HH:MM[:SS]', "
                             "Asia/Taipei unless it carries an offset. Later rows are never touched.")
    parser.add_argument("--model", action="append", default=[],
                        help="An on-prem alias to correct (repeatable). Default: every [models.*] entry "
                             "with native_messages = true now.")
    parser.add_argument("--include-today", action="store_true",
                        help="Also correct today's rows (raises today's spend against the daily limits).")
    parser.add_argument("--trust-before", action="store_true",
                        help="Correct up to --before even though the rows suggest the restart was earlier.")
    parser.add_argument("--execute", action="store_true",
                        help="Write the changes (default: dry-run, print only).")
    args = parser.parse_args()

    from app.core.config import get_model_routing_snapshot
    from app.core.database import engine
    from app.services import usage_rollup

    try:
        before = parse_when(args.before)
    except ValueError:
        parser.error("--before is not a time: use 'YYYY-MM-DD HH:MM'")
    if before > datetime.now(timezone.utc).replace(tzinfo=None):
        parser.error("--before is in the future")
    routing = get_model_routing_snapshot()
    models = args.model or native_models(routing)
    unknown = [m for m in models if m not in routing]
    if unknown:
        parser.error(f"not an on-prem model in config.toml: {', '.join(unknown)}")
    if not models:
        print("[repair] no [models.*] entry has native_messages = true: nothing to correct "
              "(name the models with --model if the setting was changed since)")
        return 0

    with Session(engine) as session:
        plans = build(session, routing, models, before,
                      include_today=args.include_today, collect=args.execute)
        _report(plans, before, args.include_today)
        problems = check(plans, before, trust_before=args.trust_before)
        for problem in problems:
            print(f"[repair] REFUSED: {problem}")
        if problems:
            session.rollback()
            return 1
        if not any(plan.rows for plan in plans):
            session.rollback()
            print("[repair] nothing to correct")
            return 0
        if not args.execute:
            session.rollback()
            print("[repair] dry-run: nothing written (use --execute to write)")
            return 0
        apply(session, plans, operator=getpass.getuser())
        print(f"[repair] corrected {sum(p.rows for p in plans):,} row(s); recorded in audit_log as {MARK}")

        days = sorted({day for plan in plans for day in plan.days})
        try:
            done, _ = usage_rollup.recompute(session, days[0], days[-1])
        except usage_rollup.RollupBusy:
            print("[repair] usage_daily is being rolled by a worker right now. Run this once it is done:")
            print(f"  uv run python scripts/rollup_usage_daily.py --recompute {days[0]} {days[-1]} --execute")
            return 2
        print(f"[repair] re-rolled {len(done)} day(s) of usage_daily"
              + ("" if done else " (none of these days is rolled yet: the rollup will read the corrected rows)"))
        return 0


if __name__ == "__main__":
    sys.exit(main())
