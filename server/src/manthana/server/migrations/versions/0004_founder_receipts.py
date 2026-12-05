"""Detach spent founder fingerprints from projects. SPDX-License-Identifier: AGPL-3.0-or-later"""

from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0004_founder_receipts"
down_revision = "0004_domain_proof"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    conn.exec_driver_sql(
        f"UPDATE {schema}.auth_state SET org_id = NULL, details = '{{}}' "
        "WHERE consumed AND id = 'founder:' || binding"
    )


def downgrade() -> None:
    raise SchemaMismatch("The original receipt owners cannot be recovered")
