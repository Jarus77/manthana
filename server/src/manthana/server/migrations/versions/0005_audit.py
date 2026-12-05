"""Project authorization audit. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0005_audit"
down_revision = "0004_credential_generations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = target_schema(conn)
    timeout = None
    if conn.dialect.name == "postgresql":
        timeout = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "project_audit",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("org_id", sa.String(), sa.ForeignKey(f"{schema}.org.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("user_id", sa.String()),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("ingress", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("resource", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("grant_ref", sa.String(), nullable=False),
        schema=schema,
    )
    op.create_index("ix_project_audit_org_id", "project_audit", ["org_id"], schema=schema)
    if timeout is not None:
        conn.execute(sa.text("SELECT pg_catalog.set_config('lock_timeout', :timeout, true)"),
                     {"timeout": timeout})


def downgrade() -> None:
    raise SchemaMismatch("Audit rollback requires a separate recovery decision")
