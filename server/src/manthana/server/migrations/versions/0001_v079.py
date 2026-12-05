"""Frozen v0.7.9 server schema.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, manifest, record_origin

revision = "0001_v079"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    for table in manifest(conn.dialect.name).values():
        conn.exec_driver_sql("\n".join(table["create_table"]))
        for index in table["indexes"]:
            conn.exec_driver_sql(index)
    record_origin(conn, "empty")


def downgrade() -> None:
    raise SchemaMismatch("The legacy baseline cannot be downgraded")
