"""Add the mail stamps of a replaced API key to users

Revision ID: d91f3b6a2c47
Revises: c2e85a7f4d16
Create Date: 2026-12-01

``users.api_key_replaced_mail_attempted_at`` / ``api_key_replaced_mailed_at``:
when the mail that tells a person their unused key was replaced
(``app/services/unused_keys.py``, sent by ``client_mail.send_due``) was last
attempted and when it went out. NULL for everyone until the unused-key job
replaces a key, and cleared when the key is regenerated.

Safe under live traffic: nullable columns without a default are
metadata-only on PostgreSQL (no table rewrite), added after
``SET LOCAL lock_timeout`` so a busy table fails the migration instead of
queueing requests behind it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "d91f3b6a2c47"
down_revision: Union[str, Sequence[str], None] = "c2e85a7f4d16"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = ("api_key_replaced_mail_attempted_at", "api_key_replaced_mailed_at")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in _COLUMNS:
        op.add_column("users", sa.Column(column, sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for column in reversed(_COLUMNS):
        op.drop_column("users", column)
