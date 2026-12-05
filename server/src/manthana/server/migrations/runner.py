"""Transactional adoption of the frozen v0.7.9 schema.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
import sqlite3
from functools import lru_cache
from importlib.resources import files
from threading import RLock
from typing import Literal, TypedDict

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Connection, Engine, MetaData, inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

_BASE = "0001_v079"
_METADATA = {"alembic_version", "foundation_bootstrap"}
# Alembic's environment and 'op' proxies are process-global.
_ALEMBIC_ENV = RLock()
# Stable database-wide transaction advisory lock shared by every runner.
_PG_LOCK = 0x4D414E54484D4947


class SchemaMismatch(RuntimeError):
    """The database cannot safely be adopted or upgraded."""


class TableDDL(TypedDict):
    create_table: list[str]
    indexes: list[str]


@lru_cache
def manifest(dialect: str) -> dict[str, TableDDL]:
    resource = files("manthana.server").joinpath("migrations", "legacy_manifest.json")
    return json.loads(resource.read_text(encoding="utf-8"))[dialect]


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "manthana.server:migrations")
    return cfg


def _lock(conn: Connection) -> None:
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _PG_LOCK})
    elif conn.dialect.name == "sqlite":
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        if not driver.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            # SQLite cannot BEGIN IMMEDIATE inside BEGIN DEFERRED. Promote the
            # caller's transaction to a writer without changing its header value.
            version = int(conn.exec_driver_sql("PRAGMA main.user_version").scalar_one())
            conn.exec_driver_sql(f"PRAGMA main.user_version = {version}")
    else:
        raise SchemaMismatch(f"Unsupported database: {conn.dialect.name}")


def record_origin(conn: Connection, origin: Literal["empty", "adopted"]) -> None:
    conn.exec_driver_sql(
        "CREATE TABLE foundation_bootstrap ("
        "id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1), "
        "origin VARCHAR NOT NULL CHECK (origin IN ('empty', 'adopted')))"
    )
    conn.execute(
        text("INSERT INTO foundation_bootstrap (id, origin) VALUES (1, :origin)"),
        {"origin": origin},
    )


def _business_tables(conn: Connection) -> set[str]:
    """Inventory only the target schema, excluding backend and extension objects."""
    if conn.dialect.name == "sqlite":
        objects = conn.exec_driver_sql(
            "SELECT type, name FROM main.sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*' AND type <> 'index'"
        )
    else:
        objects = conn.exec_driver_sql("""
            SELECT CASE WHEN c.relkind = 'r' THEN 'table' ELSE c.relkind::text END, c.relname
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relkind NOT IN ('i', 'I')
              AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
            UNION ALL
            SELECT 'function', p.proname FROM pg_catalog.pg_proc p
            JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = current_schema() AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')
            UNION ALL
            SELECT 'type', t.typname FROM pg_catalog.pg_type t
            JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname = current_schema() AND t.typrelid = 0
              AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid
                AND d.deptype IN ('e', 'i'))
            UNION ALL
            SELECT 'trigger', t.tgname FROM pg_catalog.pg_trigger t
            JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND NOT t.tgisinternal
              AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
        """)
    tables = set()
    for kind, name in objects:
        if kind != "table":
            raise SchemaMismatch(f"Unexpected {kind}: {name}")
        tables.add(name)
    return tables


def _verify_legacy(conn: Connection) -> None:
    expected = manifest(conn.dialect.name)
    if conn.dialect.name == "sqlite":
        # Raw SQLite DDL retains index expressions, collation, and predicates that
        # SQLAlchemy reflection can omit. sqlite_autoindex entries have NULL sql.
        ddl = dict(
            conn.exec_driver_sql("SELECT name, sql FROM main.sqlite_schema WHERE sql IS NOT NULL")
            .tuples()
            .all()
        )
        for name, spec in expected.items():
            indexes = (
                conn.exec_driver_sql(
                    "SELECT sql FROM main.sqlite_schema WHERE type='index' AND tbl_name=? "
                    "AND sql IS NOT NULL ORDER BY sql",
                    (name,),
                )
                .scalars()
                .all()
            )
            if ddl[name] != "\n".join(spec["create_table"]) or indexes != spec["indexes"]:
                raise SchemaMismatch(f"Legacy DDL differs for {name}")
        return

    metadata = MetaData()
    metadata.reflect(conn, only=list(expected))
    for name, spec in expected.items():
        table = metadata.tables[name]
        ddl = str(CreateTable(table).compile(conn)).strip()
        indexes = sorted(str(CreateIndex(i).compile(conn)) for i in table.indexes)
        if ddl != "\n".join(spec["create_table"]) or indexes != spec["indexes"]:
            raise SchemaMismatch(f"Legacy DDL differs for {name}")


def inspect_state(conn: Connection, scripts: ScriptDirectory) -> tuple[str | None, bool]:
    """Return current revision and whether this is an exact unversioned legacy DB."""
    tables = _business_tables(conn)
    if not tables:
        return None, False
    expected = set(manifest(conn.dialect.name))
    if tables == expected:
        _verify_legacy(conn)
        return None, True

    if not _METADATA <= tables:
        raise SchemaMismatch("Incomplete legacy schema or migration ledger")
    inspector = inspect(conn)
    for table, columns, pk in [
        ("alembic_version", ["version_num"], "version_num"),
        ("foundation_bootstrap", ["id", "origin"], "id"),
    ]:
        if [c["name"] for c in inspector.get_columns(table)] != columns or (
            inspector.get_pk_constraint(table)["constrained_columns"] != [pk]
        ):
            raise SchemaMismatch(f"Invalid migration ledger: {table}")
    revisions = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
    if len(revisions) != 1 or revisions[0] not in {r.revision for r in scripts.walk_revisions()}:
        raise SchemaMismatch("Expected one recognized current revision")
    origins = conn.exec_driver_sql("SELECT id, origin FROM foundation_bootstrap").all()
    if len(origins) != 1 or origins[0] not in ((1, "empty"), (1, "adopted")):
        raise SchemaMismatch("Invalid bootstrap origin")
    if revisions[0] == _BASE:
        if tables != expected | _METADATA:
            raise SchemaMismatch("Unexpected table set at baseline revision")
        _verify_legacy(conn)
    return revisions[0], False


def prepare_upgrade(
    conn: Connection, scripts: ScriptDirectory, ctx: MigrationContext, target: str
) -> str:
    current, adopted = inspect_state(conn, scripts)
    try:
        destination = scripts.get_revision(target)
        if destination is None:
            raise SchemaMismatch("A migration target must be at or above baseline")
        # Check ancestry before making *any* changes, including a stamp.
        list(scripts.iterate_revisions(destination.revision, current or _BASE))
    except CommandError as exc:
        raise SchemaMismatch("Unknown target or attempted downgrade") from exc
    if adopted:
        record_origin(conn, "adopted")
        ctx.stamp(scripts, _BASE)
    return destination.revision


def upgrade_connection(conn: Connection, target: str) -> str:
    """Upgrade within the supplied connection's transaction. Never commit it."""
    _lock(conn)
    cfg = _config()
    cfg.attributes["connection"] = conn
    cfg.attributes["migration_lock_held"] = True
    with _ALEMBIC_ENV:
        command.upgrade(cfg, target)
    return cfg.attributes["result"]


def migrate(engine: Engine, target: str = "head") -> str:
    with engine.begin() as conn:
        return upgrade_connection(conn, target)


def require_head(engine: Engine) -> None:
    scripts = ScriptDirectory.from_config(_config())
    with engine.begin() as conn:
        _lock(conn)
        current, _ = inspect_state(conn, scripts)
        if current is None or current != scripts.get_current_head():
            raise SchemaMismatch("Database must be migrated to the packaged head")
