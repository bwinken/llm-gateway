"""Add the AD detector's count of refused deliveries

Revision ID: e7a2c4f91b36
Revises: d6f1b3a84c27
Create Date: 2026-12-18

``ad_detector_refusals``: deliveries to ``POST /v1/webhooks/ad-detector``
that the gateway did not take, counted by the kind of refusal (a signature
that does not match, a request without one, an event format it does not
read). One row per kind, updated in place: the admin's Status tab reads it
to say why no event arrives. Nothing of a refused delivery is kept.

A new, empty table: nothing existing is locked or rewritten, and it
references no other table.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e7a2c4f91b36"
down_revision: Union[str, Sequence[str], None] = "d6f1b3a84c27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ad_detector_refusals",
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("since", sa.DateTime(), nullable=False),
        sa.Column("last_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("kind"),
    )


def downgrade() -> None:
    op.drop_table("ad_detector_refusals")
