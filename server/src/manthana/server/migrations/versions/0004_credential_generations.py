"""Bind credentials to surviving account and project incarnations.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import os
from uuid import uuid4

from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema
from sqlalchemy import text

revision = "0004_credential_generations"
down_revision = "0004_project_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    postgres = conn.dialect.name == "postgresql"
    timeout = None
    # The old delete committed its audit separately. No SQL lock can distinguish
    # an uninterrupted survivor from a replacement still awaiting that audit.
    mode = os.getenv("MANTHANA_PROJECT_ID_MIGRATION")
    if not op.get_context().opts["fresh_install"] and mode not in ("deletes-drained", "offline"):
        raise SchemaMismatch(
            "Pause project deletions, drain pending deletes and their final audits, then rerun "
            "with MANTHANA_PROJECT_ID_MIGRATION=deletes-drained. See docs/reference/cli.md."
        )
    if postgres:
        timeout = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql(
            f"LOCK TABLE {schema}.org, {schema}.purge_audit IN SHARE ROW EXCLUSIVE MODE"
        )

    generation = f"'{uuid4().hex}'"
    registry = f"{schema}.project_id_registry"
    conn.exec_driver_sql(f"ALTER TABLE {registry} ADD COLUMN generation VARCHAR")
    conn.exec_driver_sql(f"ALTER TABLE {schema}.users ADD COLUMN incarnation VARCHAR")

    # Older offline UIDs could already have been reassigned. Reissuing those
    # credentials establishes which incarnation the operator intended.
    conn.exec_driver_sql(f"""
        UPDATE {schema}.users SET incarnation={generation}
        WHERE NOT EXISTS (SELECT 1 FROM {schema}.linked_identities l WHERE l.user_id=users.id)
    """)

    selector = ("a.data->'selector'->>'delete_org' = 'true'" if postgres else
                "json_extract(a.data, '$.selector.delete_org') = 1")
    # Repair both split-commit gaps and live IDs marked retired by the previous
    # registry backfill. An org may be absent from the registry if its final
    # legacy audit arrived after that revision committed.
    conn.exec_driver_sql(f"""
        INSERT INTO {registry} (id)
        SELECT DISTINCT a.org_id FROM {schema}.purge_audit a
        WHERE NOT a.dry_run AND a.deleted > 0 AND {selector}
        ON CONFLICT (id) DO NOTHING
    """)
    reused = f"""SELECT id FROM {registry} r WHERE EXISTS
        (SELECT 1 FROM {schema}.org o WHERE o.id=r.id)
        AND (r.live_id IS NULL OR EXISTS (SELECT 1 FROM {schema}.purge_audit a
            WHERE a.org_id=r.id AND NOT a.dry_run AND a.deleted > 0 AND {selector}))"""
    if conn.exec_driver_sql(f"SELECT EXISTS ({reused})").scalar_one():
        if mode != "offline":
            raise SchemaMismatch(
                "A live project reused a deleted ID. Drain all older server replicas and rerun "
                "with MANTHANA_PROJECT_ID_MIGRATION=offline. Reissue credentials for the "
                "replacement on the upgraded server."
            )
        conn.exec_driver_sql(f"""
            UPDATE {registry} SET live_id=id, generation={generation} WHERE id IN ({reused})
        """)
    if timeout is not None:
        conn.execute(text("SELECT pg_catalog.set_config('lock_timeout', :timeout, true)"),
                     {"timeout": timeout})


def downgrade() -> None:
    raise SchemaMismatch("Dropping credential generations would revive old credentials")
