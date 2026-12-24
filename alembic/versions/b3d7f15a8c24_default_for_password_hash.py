"""Give users.password_hash a default, so the code can forget it

Revision ID: b3d7f15a8c24
Revises: e9ec71674f6a
Create Date: 2026-12-24

First of two steps that take out six columns nothing uses: ``users``'
``password_hash``, ``azure_daily_limit_usd``, ``bedrock_daily_limit_usd`` and
``acts_for_users``, ``client_rule_settings``' ``auto_email`` and
``email_repeat_days``. From this release on the code does not name them, so an
insert leaves them out. All but ``password_hash`` were nullable or had a
default; it was NOT NULL without one, and every new account would have failed.

The columns stay: the release before still names them while the instances are
restarted one after the other. The next release drops them (docs/tech-debt.md).
"""

from typing import Sequence, Union

from alembic import op


revision: str = "b3d7f15a8c24"
down_revision: Union[str, Sequence[str], None] = "e9ec71674f6a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.alter_column("users", "password_hash", server_default="")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.alter_column("users", "password_hash", server_default=None)
