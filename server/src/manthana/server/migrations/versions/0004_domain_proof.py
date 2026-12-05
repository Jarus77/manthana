"""Require positive evidence for domain joins. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0004_domain_proof"
down_revision = "0004_auth_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = target_schema(conn)
    previous = None
    if conn.dialect.name == "postgresql":
        previous = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
    # The default also applies to inserts from older replicas during rollout.
    op.add_column("org_domain", sa.Column("verified", sa.Boolean(), nullable=False,
                                          server_default=sa.false()), schema=schema)
    if previous is not None:
        conn.execute(sa.text("SELECT pg_catalog.set_config('lock_timeout', :v, true)"),
                     {"v": previous})


def downgrade() -> None:
    raise SchemaMismatch("Domain proof rollback requires a separate recovery decision")
