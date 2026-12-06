"""Phase-locked project directories. Directory evidence confers no human rights.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal

from sqlalchemy import Connection, text
from sqlmodel import Session

from .migrations.runner import SchemaMismatch, require_head_connection, target_schema

if TYPE_CHECKING:
    from .store import ServerStore

# Shared by the v0.8 API and the frozen 0002 legacy-write triggers.
PHASE_LOCK = 0x4D414E5448504841


def _phase(db: Session) -> Literal["legacy", "active"]:
    phase = db.execute(text("SELECT phase FROM foundation_state WHERE id=1")).scalar_one()
    if phase == "legacy":
        return "legacy"
    if phase == "active":
        return "active"
    raise SchemaMismatch("Unrecognized foundation phase")


def foundation_phase(db: Session, *, read_only: bool = False) -> Literal["legacy", "active"]:
    """Hold the shared phase lock through the caller's transaction."""
    conn = db.connection()
    if conn.dialect.name == "postgresql":
        conn.execute(
            text("SELECT pg_catalog.pg_advisory_xact_lock_shared(:key)"), {"key": PHASE_LOCK}
        )
    else:
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        if not driver.in_transaction:
            conn.exec_driver_sql("BEGIN" if read_only else "BEGIN IMMEDIATE")
    return _phase(db)


def backfill_directory(conn: Connection) -> None:
    """Rebuild the pre-activation snapshot from current evidence and the journal.

    Prefer the current directory to the journal, then the most recent released
    capture. Neither another project's label nor an invite's addressee is evidence
    of an actor's name. A real delete suppresses fallback evidence for that key.
    """
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    conn.exec_driver_sql(f"DELETE FROM {schema}.project_actor")
    conn.exec_driver_sql(f"DELETE FROM {schema}.project_team")
    conn.exec_driver_sql(f"""
        INSERT INTO {schema}.project_actor (org_id, id, team_id, display_name)
        SELECT org_id, id, team_id, label FROM (
            SELECT evidence.*, row_number() OVER (
                PARTITION BY evidence.org_id, evidence.id
                ORDER BY priority, started_at DESC, capture_id DESC
            ) AS choice FROM (
                SELECT a.org_id, a.id, a.team_id, coalesce(a.display_name, j.label) AS label,
                       1 AS priority, '' AS started_at, '' AS capture_id
                FROM {schema}.actor a LEFT JOIN {schema}.directory_journal j
                    ON j.kind='actor' AND j.org_id=a.org_id AND j.id=a.id AND NOT j.deleted
                UNION ALL
                SELECT org_id, id, team_id, label, 2, '', '' FROM {schema}.directory_journal
                    WHERE kind='actor' AND NOT deleted
                UNION ALL
                SELECT org_id, actor, team_id, NULL, 3, started_at, id
                    FROM {schema}.released_compaction WHERE released
            ) evidence JOIN {schema}.org ON org.id=evidence.org_id
            WHERE evidence.org_id <> '' AND evidence.id <> '' AND evidence.team_id <> ''
              AND NOT EXISTS (SELECT 1 FROM {schema}.directory_journal j WHERE j.kind='actor'
                  AND j.org_id=evidence.org_id AND j.id=evidence.id AND j.deleted)
        ) ranked WHERE choice=1
    """)
    conn.exec_driver_sql(f"""
        INSERT INTO {schema}.project_team (org_id, id, name)
        SELECT keys.org_id, keys.id, coalesce(team.name, journal.label, keys.id)
        FROM (
            SELECT org_id, id FROM {schema}.team
            UNION SELECT org_id, id FROM {schema}.directory_journal WHERE kind='team'
            UNION SELECT org_id, team_id FROM {schema}.actor
            UNION SELECT org_id, team_id FROM {schema}.project_actor
            UNION SELECT org_id, team_id FROM {schema}.released_compaction WHERE released
            UNION SELECT org_id, team_id FROM {schema}.invite
        ) keys JOIN {schema}.org ON org.id=keys.org_id
        LEFT JOIN {schema}.team ON team.org_id=keys.org_id AND team.id=keys.id
        LEFT JOIN {schema}.directory_journal journal ON journal.kind='team'
            AND journal.org_id=keys.org_id AND journal.id=keys.id
        WHERE keys.org_id <> '' AND keys.id <> '' AND NOT coalesce(journal.deleted, FALSE)
    """)
    # Freeze the same first registered team the legacy onboarding lookup uses.
    # An actor, invite or capture can introduce a room but cannot make it the default.
    conn.exec_driver_sql(f"""
        UPDATE {schema}.project_team SET onboarding_default=TRUE
        WHERE (org_id, id) IN (
            SELECT o.id, (SELECT t.id FROM {schema}.team t WHERE t.org_id=o.id LIMIT 1)
            FROM {schema}.org o
        )
    """)
    conn.exec_driver_sql(f"""
        UPDATE {schema}.foundation_state SET orphan_count=(
            SELECT count(*) FROM (
                SELECT org_id, id, id AS team_id FROM {schema}.team
                UNION ALL SELECT org_id, id, team_id FROM {schema}.actor
                UNION ALL SELECT org_id, actor, team_id FROM {schema}.released_compaction
                    WHERE released
                UNION ALL SELECT org_id, team_id, team_id FROM {schema}.invite
                UNION ALL SELECT org_id, actor, actor FROM {schema}.revoked_token
                    WHERE actor IS NOT NULL
            ) e LEFT JOIN {schema}.org ON org.id=e.org_id
            WHERE org.id IS NULL OR e.org_id='' OR e.id='' OR e.team_id=''
        ) WHERE id=1
    """)


def reconcile_directory(db: Session) -> None:
    """Called under the exclusive phase lock, before activating any component."""
    if _phase(db) == "legacy":
        backfill_directory(db.connection())


def activate_foundation(store: ServerStore) -> None:
    from .collaboration import reconcile_rooms
    from .identity import reconcile_identities

    with store.transaction() as db:
        require_head_connection(db.connection())
        if db.connection().dialect.name == "postgresql":
            db.execute(text("SET LOCAL statement_timeout = '5s'"))
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SELECT pg_catalog.pg_advisory_xact_lock(:key)"), {"key": PHASE_LOCK})
        if _phase(db) == "active":
            return
        if db.connection().dialect.name == "postgresql":
            # Legacy invite/capture/purge transactions can write evidence without
            # touching a directory row. Finish those before taking the snapshot.
            db.execute(
                text(
                    "LOCK TABLE org, team, actor, invite, released_compaction, "
                    "revoked_token, identity IN SHARE MODE"
                )
            )
        reconcile_directory(db)
        reconcile_identities(db)
        reconcile_rooms(db)
        db.execute(text("DELETE FROM directory_journal"))
        db.execute(text("UPDATE foundation_state SET phase='active' WHERE id=1"))
