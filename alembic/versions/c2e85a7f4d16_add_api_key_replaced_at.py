"""Add users.api_key_replaced_at

Revision ID: c2e85a7f4d16
Revises: b7e2d94c1a30
Create Date: 2026-12-01

``users.api_key_replaced_at``: when the unused-key job
(``app/services/unused_keys.py``) replaced a person's API key because it had
not been used for ``UNUSED_KEY_DAYS``. NULL for everyone until the job is
switched to ``enforce`` (``UNUSED_KEY_MODE``) and finds one, and NULL again
once the key is regenerated any other way. The dashboard reads it to tell
the person; nothing on the request path does.

Safe under live traffic: a nullable column without a default is
metadata-only on PostgreSQL (no table rewrite), added after
``SET LOCAL lock_timeout`` so a busy table fails the migration instead of
queueing requests behind it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c2e85a7f4d16"
down_revision: Union[str, Sequence[str], None] = "b7e2d94c1a30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("users", sa.Column("api_key_replaced_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("users", "api_key_replaced_at")
