"""Add tenant-scoped directories alongside the v0.7.9 writer.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from alembic import op
from manthana.server.directory import backfill_directory
from manthana.server.migrations.runner import SchemaMismatch, target_schema
from sqlalchemy import Connection, text

revision = "0002_directory"
down_revision = "0001_v079"
branch_labels = None
depends_on = None


def _record(table: str, row: str, *, deleted: bool = False) -> str:
    """Fold OLD and NEW independently by tenant, without retaining a write log."""
    label = f"{row}.name" if table == "team" else f"{row}.display_name"
    # A delete discards the label even if a capture already nulled OLD.display_name.
    if deleted:
        label = "NULL"
    team = "NULL" if table == "team" else f"{row}.team_id"
    record = f"""
        INSERT INTO directory_journal (org_id, kind, id, team_id, label, deleted)
        SELECT {row}.org_id, '{table}', {row}.id, {team}, {label}, {str(deleted).upper()}
        WHERE EXISTS (SELECT 1 FROM org WHERE id={row}.org_id)
        ON CONFLICT (org_id, kind, id) DO UPDATE SET team_id=excluded.team_id,
            label={"NULL" if deleted else "coalesce(excluded.label, directory_journal.label)"},
            deleted=excluded.deleted;
    """
    if table == "actor":
        # A move or actor deletion leaves its observed team in the directory.
        # Only explicit team writes can change its label or clear a team tombstone.
        record += f"""
            INSERT INTO directory_journal (org_id, kind, id, deleted)
            SELECT {row}.org_id, 'team', {row}.team_id, FALSE
            WHERE {row}.team_id <> '' AND EXISTS (SELECT 1 FROM org WHERE id={row}.org_id)
            ON CONFLICT (org_id, kind, id) DO NOTHING;
        """
    return record


def _install_triggers(conn: Connection, schema: str, table: str) -> None:
    name = f"journal_{table}"
    phase = "(SELECT phase FROM foundation_state WHERE id=1)"
    old = _record(table, "OLD")
    new = _record(table, "NEW")
    remove = _record(table, "OLD", deleted=True)
    if conn.dialect.name == "sqlite":
        for action, body in (("insert", new), ("update", old + new), ("delete", remove)):
            conn.exec_driver_sql(f"""
                CREATE TRIGGER {schema}.{name}_{action} AFTER {action} ON {table}
                WHEN {phase}='legacy' BEGIN {body} END
            """)
    else:
        conn.exec_driver_sql(f"""
            CREATE FUNCTION {schema}.{name}() RETURNS trigger LANGUAGE plpgsql
            SET search_path TO pg_catalog, {schema}, pg_temp AS $journal$
            BEGIN
                PERFORM pg_catalog.pg_advisory_xact_lock_shared({0x4D414E5448504841});
                IF {phase}='legacy' THEN
                    IF TG_OP='UPDATE' THEN {old} END IF;
                    IF TG_OP='DELETE' THEN {remove} ELSE {new} END IF;
                END IF;
                RETURN NULL;
            END;
            $journal$
        """)
        conn.exec_driver_sql(f"""
            CREATE TRIGGER {name} AFTER INSERT OR UPDATE OR DELETE ON {schema}.{table}
            FOR EACH ROW EXECUTE FUNCTION {schema}.{name}()
        """)


def upgrade() -> None:
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    caller_timeouts = None
    if conn.dialect.name == "postgresql":
        caller_timeouts = conn.exec_driver_sql(
            "SELECT pg_catalog.current_setting('statement_timeout') AS statement_timeout, "
            "pg_catalog.current_setting('lock_timeout') AS lock_timeout"
        ).mappings().one()
        # lock_timeout covers waiting; statement_timeout also bounds each scan
        # while trigger installation holds writer-conflicting table locks.
        conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql(
            f"LOCK TABLE {schema}.team, {schema}.actor IN SHARE ROW EXCLUSIVE MODE"
        )
    org_table = f"{schema}.org" if conn.dialect.name == "postgresql" else "org"
    tenant = f"org_id VARCHAR NOT NULL REFERENCES {org_table}(id) ON DELETE CASCADE"
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.foundation_state (
            id INTEGER NOT NULL PRIMARY KEY CHECK (id=1),
            phase VARCHAR NOT NULL CHECK (phase IN ('legacy', 'active')),
            orphan_count INTEGER NOT NULL
        )
    """)
    conn.exec_driver_sql(f"""
        INSERT INTO {schema}.foundation_state
        SELECT 1, CASE WHEN origin='adopted' OR EXISTS (SELECT 1 FROM {schema}.org)
                       THEN 'legacy' ELSE 'active' END, 0
        FROM {schema}.foundation_bootstrap WHERE id=1
    """)
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.project_team (
            {tenant}, id VARCHAR NOT NULL, name VARCHAR NOT NULL,
            onboarding_default BOOLEAN NOT NULL DEFAULT FALSE, PRIMARY KEY (org_id, id)
        )
    """)
    op.create_index(
        "uq_project_team_onboarding_default", "project_team", ["org_id"],
        unique=True, schema=target_schema(conn),
        postgresql_where=text("onboarding_default"), sqlite_where=text("onboarding_default"),
    )
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.project_actor (
            {tenant}, id VARCHAR NOT NULL, team_id VARCHAR NOT NULL, display_name VARCHAR,
            PRIMARY KEY (org_id, id)
        )
    """)
    conn.exec_driver_sql(f"""
        CREATE TABLE {schema}.directory_journal (
            {tenant}, kind VARCHAR NOT NULL, id VARCHAR NOT NULL, team_id VARCHAR,
            label VARCHAR, deleted BOOLEAN NOT NULL, PRIMARY KEY (org_id, kind, id)
        )
    """)
    for table in ("team", "actor"):
        _install_triggers(conn, schema, table)
    backfill_directory(conn)
    if caller_timeouts is not None:
        conn.execute(text(
            "SELECT pg_catalog.set_config('statement_timeout', :statement_timeout, true), "
            "pg_catalog.set_config('lock_timeout', :lock_timeout, true)"
        ), dict(caller_timeouts))


def downgrade() -> None:
    raise SchemaMismatch("Directory rollback requires a separate recovery decision")
