"""Durable worker queue. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0006_jobs"
down_revision = "0005_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = target_schema(conn)
    timeout = None
    if conn.dialect.name == "postgresql":
        timeout = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")

    def org_column():
        return sa.Column(
            "org_id", sa.String(), sa.ForeignKey(f"{schema}.org.id", ondelete="CASCADE")
        )

    scope = (
        "(org_id IS NULL AND scope = 'system') OR (org_id IS NOT NULL AND scope = 'org:' || org_id)"
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.String(), primary_key=True),
        org_column(),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(none_as_null=True)),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("available_at", sa.Float(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("token", sa.String()),
        sa.Column("worker", sa.String()),
        sa.Column("error", sa.String()),
        sa.Column("initiating_uid", sa.String()),
        sa.Column("grant_fingerprint", sa.String()),
        sa.Column("grant_expires_at", sa.Integer()),
        sa.CheckConstraint(scope),
        sa.CheckConstraint("state IN ('queued','running','done','dead')"),
        sa.UniqueConstraint("scope", "kind", "key"),
        schema=schema,
    )
    active = sa.text("kind = 'mine' AND state IN ('queued','running')")
    op.create_index(
        "uq_active_mine",
        "jobs",
        ["org_id"],
        unique=True,
        schema=schema,
        sqlite_where=active,
        postgresql_where=active,
    )
    op.create_index("ix_jobs_org_id", "jobs", ["org_id"], schema=schema)
    op.create_index("ix_jobs_due", "jobs", ["state", "available_at"], schema=schema)
    op.create_table(
        "job_receipts",
        sa.Column(
            "job_id",
            sa.String(),
            sa.ForeignKey(f"{schema}.jobs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("item_key", sa.String(), primary_key=True),
        schema=schema,
    )
    op.create_table(
        "schedule_cursors",
        sa.Column("scope", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        org_column(),
        sa.Column("next_due", sa.Float(), nullable=False),
        sa.CheckConstraint(scope),
        schema=schema,
    )
    op.create_index("ix_schedule_cursors_org_id", "schedule_cursors", ["org_id"], schema=schema)
    if timeout is not None:
        conn.execute(
            sa.text("SELECT pg_catalog.set_config('lock_timeout', :timeout, true)"),
            {"timeout": timeout},
        )


def downgrade() -> None:
    raise SchemaMismatch("Queue rollback requires a separate recovery decision")
