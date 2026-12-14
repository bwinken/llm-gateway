"""Rename the guardrail weekly report to guardrails

Revision ID: c5e8a2d47f19
Revises: a7d4e19c53b6
Create Date: 2026-12-14

The Qwen3Guard-Gen guardrail is gone and its weekly report now reports Guardrails'
verdicts under the name ``guardrails`` (app/services/weekly_reports.py). The
schedule an admin set for the old report (day, time, recipients, and the
week it last mailed) is kept under the new name, so the mail keeps going out
to the same people and no week is mailed twice. One UPDATE of at most one
row of ``report_schedules``: instant and safe under live traffic. A site
that already has a ``guardrails`` row keeps it, and the old row is left where it
is (no report reads it).
"""

from typing import Sequence, Union

from alembic import op


revision: str = "c5e8a2d47f19"
down_revision: Union[str, Sequence[str], None] = "a7d4e19c53b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _rename(old: str, new: str) -> None:
    op.execute(
        f"UPDATE report_schedules SET name = '{new}' WHERE name = '{old}' "
        f"AND NOT EXISTS (SELECT 1 FROM report_schedules WHERE name = '{new}')"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _rename("guardrail", "guardrails")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _rename("guardrails", "guardrail")
