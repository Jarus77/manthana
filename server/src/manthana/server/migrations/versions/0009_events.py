"""Ordered thread events and the evidence behind derived copies.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0009_events"
down_revision = "0008_rooms_threads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    parent = f"{schema}." if conn.dialect.name == "postgresql" else ""
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.thread_events (
            org_id VARCHAR NOT NULL, room_id VARCHAR NOT NULL, thread_id VARCHAR NOT NULL,
            id VARCHAR NOT NULL, seq INTEGER NOT NULL, actor_user_id VARCHAR NOT NULL,
            source VARCHAR NOT NULL, grant_used VARCHAR NOT NULL, request_id VARCHAR NOT NULL,
            text_hash VARCHAR NOT NULL, text VARCHAR, purged BOOLEAN DEFAULT FALSE NOT NULL,
            created_at VARCHAR NOT NULL,
            PRIMARY KEY (org_id,room_id,thread_id,id),
            UNIQUE (org_id,room_id,thread_id,seq),
            UNIQUE (org_id,room_id,thread_id,actor_user_id,request_id),
            FOREIGN KEY (org_id,room_id,thread_id) REFERENCES {parent}threads(org_id,room_id,id)
                ON DELETE CASCADE
        )
    """)
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.event_sources (
            org_id VARCHAR NOT NULL, room_id VARCHAR NOT NULL, thread_id VARCHAR NOT NULL,
            event_id VARCHAR NOT NULL, compaction_id VARCHAR NOT NULL,
            PRIMARY KEY (org_id,room_id,thread_id,event_id,compaction_id),
            FOREIGN KEY (org_id,room_id,thread_id,event_id)
                REFERENCES {parent}thread_events(org_id,room_id,thread_id,id) ON DELETE CASCADE
        )
    """)
    op.create_index("ix_event_sources_compaction", "event_sources", ["org_id", "compaction_id"],
                    schema=target_schema(conn))


def downgrade() -> None:
    raise SchemaMismatch("Event rollback requires a separate recovery decision")
