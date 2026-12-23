"""Add who has the auto mode review's hook

Revision ID: e9ec71674f6a
Revises: a4d8e2c61f39
Create Date: 2026-12-23

``tool_review_users``: one row per account whose Claude Code hook has called
(``hook_seen_at``), or who said they don't use auto mode (``dismissed_at``).
The dashboard asks the others to add the hook, and the admin's card counts them.

A new table with no foreign key: nothing existing is touched, and the previous
version keeps working on the new schema, which the rolling restart needs.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e9ec71674f6a"
down_revision: Union[str, Sequence[str], None] = "a4d8e2c61f39"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tool_review_users",
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("hook_seen_at", sa.DateTime(), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("username"),
    )


def downgrade() -> None:
    op.drop_table("tool_review_users")
