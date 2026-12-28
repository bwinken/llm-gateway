"""Drop six columns nothing uses

Revision ID: c8e1a4f27d90
Revises: b3d7f15a8c24
Create Date: 2026-12-28

Second of two steps (the first: ``b3d7f15a8c24``, 0.7.4, since when the code
names none of them): ``users``' ``password_hash``, ``azure_daily_limit_usd``,
``bedrock_daily_limit_usd`` and ``acts_for_users``, ``client_rule_settings``'
``auto_email`` and ``email_repeat_days``.

0.7.3 and older name them in every query of these tables: every instance must
run 0.7.4 before this is applied. Dropping a column is metadata-only.

The downgrade brings the columns back, empty or at their defaults; what they
held is gone (nothing had read it for releases).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c8e1a4f27d90"
down_revision: Union[str, Sequence[str], None] = "b3d7f15a8c24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "azure_daily_limit_usd")
    op.drop_column("users", "bedrock_daily_limit_usd")
    op.drop_column("users", "acts_for_users")
    op.drop_column("client_rule_settings", "auto_email")
    op.drop_column("client_rule_settings", "email_repeat_days")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("users", sa.Column("password_hash", sa.String(), server_default="", nullable=False))
    op.add_column("users", sa.Column("azure_daily_limit_usd", sa.Float(), nullable=True))
    op.add_column("users", sa.Column("bedrock_daily_limit_usd", sa.Float(), nullable=True))
    op.add_column("users", sa.Column("acts_for_users", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("client_rule_settings", sa.Column("auto_email", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("client_rule_settings", sa.Column("email_repeat_days", sa.Integer(), server_default="0", nullable=False))
