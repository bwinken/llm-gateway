"""Add the prompt-cache counts to usage_logs and usage_daily

Revision ID: b7e2d94c1a30
Revises: a4d81e6c2f95
Create Date: 2026-12-01

``usage_logs.cached_tokens`` / ``cache_write_tokens``: the prompt-cache
reads and writes the downstream reported for a request (both already part of
``input_tokens``), which the cost was computed from but nothing kept.
``usage_daily`` gets their sums. Rows from before this revision hold 0:
the counts start with the first request after the upgrade.

Safe under live traffic: an integer column with a constant
``server_default`` is metadata-only on PostgreSQL 11+ (no table rewrite of
``usage_logs``), added after ``SET LOCAL lock_timeout`` so a busy table fails
the migration instead of queueing requests behind it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b7e2d94c1a30"
down_revision: Union[str, Sequence[str], None] = "a4d81e6c2f95"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in ("cached_tokens", "cache_write_tokens"):
        op.add_column("usage_logs", sa.Column(column, sa.Integer(), nullable=False, server_default="0"))
        op.add_column("usage_daily", sa.Column(column, sa.BigInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in ("cached_tokens", "cache_write_tokens"):
        op.drop_column("usage_daily", column)
        op.drop_column("usage_logs", column)
