"""Add the person an AD detector event named

Revision ID: a4d8e2c61f39
Revises: e7a2c4f91b36
Create Date: 2026-12-21

``ad_detector_events.username``: the person an event about one person
named, so the admin's AD detector page (``GET /admin/ad-detector``) can list
who changed in the directory and what. Empty for every other event, and for
the rows taken before this column existed.

One column with a constant default: metadata-only on PostgreSQL >= 11, so
nothing is rewritten. The previous version keeps working on the new schema
(it inserts without the column and gets the default), which the rolling
restart needs.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a4d8e2c61f39"
down_revision: Union[str, Sequence[str], None] = "e7a2c4f91b36"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("ad_detector_events", sa.Column("username", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("ad_detector_events", "username")
