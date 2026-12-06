"""Scope room memberships and threads to their project.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.collaboration import backfill_rooms
from manthana.server.migrations.runner import SchemaMismatch, target_schema
from sqlalchemy import text

revision = "0008_rooms_threads"
down_revision = "0007_raw_intents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    parent = f"{schema}." if conn.dialect.name == "postgresql" else ""
    timeout = None
    if parent:
        timeout = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        # The backfill reads one snapshot of memberships, capture links and rooms.
        conn.exec_driver_sql(
            f"LOCK TABLE {schema}.project_memberships, {schema}.project_actor, "
            f"{schema}.project_team IN SHARE MODE"
        )
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.room_memberships (
            org_id VARCHAR NOT NULL, room_id VARCHAR NOT NULL, user_id VARCHAR NOT NULL,
            created_at VARCHAR NOT NULL,
            PRIMARY KEY (org_id,room_id,user_id),
            FOREIGN KEY (org_id,room_id) REFERENCES {parent}project_team(org_id,id)
                ON DELETE CASCADE,
            FOREIGN KEY (org_id,user_id) REFERENCES {parent}project_memberships(org_id,user_id)
                ON DELETE CASCADE
        )
    """)
    # Owners are provenance only: no user FK, so removing an account keeps shared history.
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.threads (
            org_id VARCHAR NOT NULL, room_id VARCHAR NOT NULL, id VARCHAR NOT NULL,
            owner_user_id VARCHAR NOT NULL,
            visibility VARCHAR NOT NULL CHECK (visibility IN ('private','shared')),
            title VARCHAR NOT NULL, next_seq INTEGER NOT NULL DEFAULT 1,
            created_at VARCHAR NOT NULL,
            PRIMARY KEY (org_id,room_id,id),
            FOREIGN KEY (org_id,room_id) REFERENCES {parent}project_team(org_id,id)
                ON DELETE CASCADE
        )
    """)
    op.create_index("ix_room_memberships_member", "room_memberships", ["org_id", "user_id"],
                    schema=target_schema(conn))
    backfill_rooms(conn)
    if timeout is not None:
        conn.execute(text("SELECT pg_catalog.set_config('lock_timeout', :timeout, true)"),
                     {"timeout": timeout})


def downgrade() -> None:
    raise SchemaMismatch("Room and thread rollback requires a separate recovery decision")
