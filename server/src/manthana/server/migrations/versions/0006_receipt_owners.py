"""Own item receipts by the affected org and retain delegated revocation keys.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0006_receipt_owners"
down_revision = "0006_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = target_schema(conn)
    quoted = conn.dialect.identifier_preparer.quote_schema(schema)
    timeout = None
    if conn.dialect.name == "postgresql":
        timeout = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql(f"LOCK TABLE {quoted}.jobs, {quoted}.job_receipts IN EXCLUSIVE MODE")

    op.add_column("jobs", sa.Column("grant_revocation_key", sa.String()), schema=schema)
    # The audit fingerprint alone cannot identify a named session's blocklist entry.
    conn.exec_driver_sql(f"""
        UPDATE {quoted}.jobs SET state='dead', error='unauthorized', token=NULL, worker=NULL
        WHERE initiating_uid IS NOT NULL AND state IN ('queued', 'running')
    """)
    op.create_table(
        "owned_receipts",
        sa.Column("job_id", sa.String(), sa.ForeignKey(f"{schema}.jobs.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("org_id", sa.String(), sa.ForeignKey(f"{schema}.org.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("item_key", sa.String(), primary_key=True),
        schema=schema,
    )
    conn.exec_driver_sql(f"""
        INSERT INTO {quoted}.owned_receipts (job_id, org_id, item_key)
        SELECT r.job_id, j.org_id, r.item_key
        FROM {quoted}.job_receipts r JOIN {quoted}.jobs j ON j.id=r.job_id
    """)
    op.drop_table("job_receipts", schema=schema)
    op.rename_table("owned_receipts", "job_receipts", schema=schema)
    op.create_index("ix_job_receipts_org_id", "job_receipts", ["org_id"], schema=schema)
    if timeout is not None:
        conn.execute(sa.text("SELECT pg_catalog.set_config('lock_timeout', :timeout, true)"),
                     {"timeout": timeout})


def downgrade() -> None:
    raise SchemaMismatch("Queue rollback requires a separate recovery decision")
