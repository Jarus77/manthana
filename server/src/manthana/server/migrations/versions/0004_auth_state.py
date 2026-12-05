"""Add expiring sign-in and legacy claim records. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0004_auth_state"
down_revision = "0003_users"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = target_schema(op.get_bind())
    op.create_table(
        "auth_state",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("binding", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("consumed", sa.Boolean(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("org_id", sa.String(), sa.ForeignKey(f"{schema}.org.id", ondelete="CASCADE")),
        schema=schema,
    )
    for column in ("org_id", "expires_at"):
        op.create_index(f"ix_auth_state_{column}", "auth_state", [column], schema=schema)


def downgrade() -> None:
    raise SchemaMismatch("Auth state rollback requires a separate recovery decision")
