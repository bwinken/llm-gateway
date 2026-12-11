"""Add status_probes

Revision ID: a7d4e19c53b6
Revises: e5a17c93b4d2
Create Date: 2026-12-11

``status_probes``: the background status check's latest look at each outside
service the gateway is set up to use (Keycloak's signing keys, Langfuse, the
guard model, each Azure endpoint): whether it answered, a short line, when
it was checked and since when it is in that state. One row per thing
checked, updated in place by the job (``app/services/status_probe.py``), so
the admin's *Status* tab shows the same on every worker. A handful of rows;
it never grows.

A new, empty table: nothing existing is locked or rewritten.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a7d4e19c53b6"
down_revision: Union[str, Sequence[str], None] = "e5a17c93b4d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "status_probes",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("detail", sa.String(), nullable=False, server_default=""),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("since", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )


def downgrade() -> None:
    op.drop_table("status_probes")
