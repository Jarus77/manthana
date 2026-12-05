"""Add stable human accounts and per-project memberships.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.identity import backfill_identities
from manthana.server.migrations.runner import SchemaMismatch, target_schema
from sqlalchemy import text

revision = "0003_users"
down_revision = "0002_directory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    parent = f"{schema}." if conn.dialect.name == "postgresql" else ""
    caller_timeouts = None
    if parent:
        # Bound the wait for in-flight legacy signups/deletions. Once these locks are held,
        # orgs and identities describe one committed snapshot through the end of the revision.
        caller_timeouts = (
            conn.exec_driver_sql(
                "SELECT pg_catalog.current_setting('statement_timeout') AS statement_timeout, "
                "pg_catalog.current_setting('lock_timeout') AS lock_timeout"
            )
            .mappings()
            .one()
        )
        conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql(f"LOCK TABLE {schema}.org, {schema}.identity IN SHARE MODE")
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.users (
            id VARCHAR PRIMARY KEY NOT NULL, email VARCHAR NOT NULL,
            display_name VARCHAR, created_at VARCHAR NOT NULL
        )
    """)
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.linked_identities (
            provider VARCHAR NOT NULL CHECK (provider IN ('google','slack','microsoft')),
            issuer VARCHAR NOT NULL, subject VARCHAR NOT NULL,
            user_id VARCHAR NOT NULL REFERENCES {parent}users(id) ON DELETE CASCADE,
            PRIMARY KEY (provider,issuer,subject)
        )
    """)
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.project_memberships (
            org_id VARCHAR NOT NULL REFERENCES {parent}org(id) ON DELETE CASCADE,
            user_id VARCHAR NOT NULL REFERENCES {parent}users(id) ON DELETE CASCADE,
            role VARCHAR NOT NULL CHECK (role IN ('founder','engineer')),
            created_at VARCHAR NOT NULL, capture_actor_id VARCHAR,
            PRIMARY KEY (org_id,user_id), FOREIGN KEY (org_id,capture_actor_id)
                REFERENCES {parent}project_actor(org_id,id)
        )
    """)
    for table in ("linked_identities", "project_memberships"):
        op.create_index(f"ix_{table}_user_id", table, ["user_id"], schema=target_schema(conn))
    phase = conn.exec_driver_sql(f"SELECT phase FROM {schema}.foundation_state").scalar_one()
    backfill_identities(conn, strict=phase == "active")
    if caller_timeouts is not None:
        conn.execute(
            text(
                "SELECT pg_catalog.set_config('statement_timeout', :statement_timeout, true), "
                "pg_catalog.set_config('lock_timeout', :lock_timeout, true)"
            ),
            dict(caller_timeouts),
        )


def downgrade() -> None:
    raise SchemaMismatch("Account rollback requires a separate recovery decision")
