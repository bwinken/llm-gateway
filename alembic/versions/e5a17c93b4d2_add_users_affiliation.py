"""Add users.affiliation

Revision ID: e5a17c93b4d2
Revises: d91f3b6a2c47
Create Date: 2026-12-10

``users.affiliation``: whose employee a person is, by the Keycloak role that
lets them into the gateway: ``parent`` (a role named in
``KEYCLOAK_USER_ROLES``) or ``subsidiary`` (one named in
``KEYCLOAK_SUBSIDIARY_ROLES``). Empty for everyone until the person next
signs in (or an application names them and the gateway asks Keycloak), for
service accounts, and while sign-in is AuthCenter. A record only: both are
let in alike.

Safe under live traffic: a column with a constant default is metadata-only
on PostgreSQL 11 and later (no table rewrite), added after
``SET LOCAL lock_timeout`` so a busy table fails the migration instead of
queueing requests behind it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e5a17c93b4d2"
down_revision: Union[str, Sequence[str], None] = "d91f3b6a2c47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("users", sa.Column("affiliation", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("users", "affiliation")
