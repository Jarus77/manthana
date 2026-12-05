"""Frozen v0.7.9 server schema.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, manifest, record_origin, target_schema

revision = "0001_v079"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    for table in manifest(conn.dialect.name).values():
        ddl = "\n".join(table["create_table"])
        conn.exec_driver_sql(ddl.replace("CREATE TABLE ", f"CREATE TABLE {schema}.", 1))
        for index in table["indexes"]:
            # SQLite resolves the table in the index's schema. PostgreSQL
            # infers the index's schema from the qualified table instead.
            if conn.dialect.name == "sqlite":
                index = index.replace("INDEX ", f"INDEX {schema}.", 1)
            else:
                index = index.replace(" ON ", f" ON {schema}.", 1)
            conn.exec_driver_sql(index)
    record_origin(conn, "empty")


def downgrade() -> None:
    raise SchemaMismatch("The legacy baseline cannot be downgraded")
