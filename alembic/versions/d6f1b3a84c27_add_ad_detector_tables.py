"""Add the AD detector's tables

Revision ID: d6f1b3a84c27
Revises: c5e8a2d47f19
Create Date: 2026-12-17

What the directory's change detector sends to ``POST /v1/webhooks/ad-detector``
(``app/services/ad_detector.py``):

- ``ad_detector_events``: each event taken, by the detector's own event id,
  so a second delivery is not applied again.
- ``ad_detector_users``: what the detector last said of each person, by the
  directory's id for them, with the detector's ``rev`` so an older state
  never replaces a newer one.
- ``ad_detector_syncs``: each resend of everything, and whether it was seen
  whole.
- ``ad_detector_access``: whether each person's roles let them use the
  gateway, as the role check (``app/services/ad_detector_roles.py``) last
  read it, and whom it suspended for having lost theirs.

New, empty tables: nothing existing is locked or rewritten. They reference
no other table (an account is found by its username).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "d6f1b3a84c27"
down_revision: Union[str, Sequence[str], None] = "c5e8a2d47f19"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ad_detector_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("detail", sa.String(), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ad_detector_events_received_at", "ad_detector_events", ["received_at"])
    op.create_index("ix_ad_detector_events_type_received", "ad_detector_events", ["type", "received_at"])
    op.create_table(
        "ad_detector_users",
        sa.Column("guid", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("org_code", sa.String(), nullable=False, server_default=""),
        sa.Column("rev", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("renamed_from", sa.String(), nullable=False, server_default=""),
        sa.Column("renamed_at", sa.DateTime(), nullable=True),
        sa.Column("sync_id", sa.String(), nullable=False, server_default=""),
        sa.Column("seen_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("guid"),
    )
    op.create_index("ix_ad_detector_users_username", "ad_detector_users", ["username"])
    op.create_table(
        "ad_detector_syncs",
        sa.Column("sync_id", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("users_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("users_seen", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("aligned", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("absent", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("sync_id"),
    )
    op.create_table(
        "ad_detector_access",
        sa.Column("guid", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("has_access", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("seen_at", sa.DateTime(), nullable=False),
        sa.Column("lost_at", sa.DateTime(), nullable=True),
        sa.Column("suspended_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("guid"),
    )
    op.create_index("ix_ad_detector_access_username", "ad_detector_access", ["username"])


def downgrade() -> None:
    op.drop_index("ix_ad_detector_access_username", table_name="ad_detector_access")
    op.drop_table("ad_detector_access")
    op.drop_table("ad_detector_syncs")
    op.drop_index("ix_ad_detector_users_username", table_name="ad_detector_users")
    op.drop_table("ad_detector_users")
    op.drop_index("ix_ad_detector_events_type_received", table_name="ad_detector_events")
    op.drop_index("ix_ad_detector_events_received_at", table_name="ad_detector_events")
    op.drop_table("ad_detector_events")
