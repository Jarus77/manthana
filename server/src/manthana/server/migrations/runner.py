"""Transactional adoption of the frozen v0.7.9 schema.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
import re
import sqlite3
from copy import copy
from functools import lru_cache
from importlib.resources import files
from threading import RLock
from typing import Literal, TypedDict

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Connection, Engine, MetaData, create_engine, text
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


def _lock(conn: Connection, *, read_only: bool = False) -> None:
    if conn.dialect.name == "postgresql":
        lock = "pg_advisory_xact_lock_shared" if read_only else "pg_advisory_xact_lock"
        conn.execute(text(f"SELECT pg_catalog.{lock}(:key)"), {"key": _PG_LOCK})
    elif conn.dialect.name == "sqlite":
        driver = conn.connection.driver_connection
        assert isinstance(driver, sqlite3.Connection)
        if not driver.in_transaction:
            conn.exec_driver_sql("BEGIN" if read_only else "BEGIN IMMEDIATE")
        elif not read_only:
            # SQLite cannot BEGIN IMMEDIATE inside BEGIN DEFERRED. Promote the
            # caller's transaction to a writer without changing its header value.
            version = int(conn.exec_driver_sql("PRAGMA main.user_version").scalar_one())
            conn.exec_driver_sql(f"PRAGMA main.user_version = {version}")
    else:
        raise SchemaMismatch(f"Unsupported database: {conn.dialect.name}")


def target_schema(conn: Connection) -> str:
    if conn.dialect.name == "sqlite":
        return "main"
    schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
    if schema is None:
        raise SchemaMismatch("Missing target schema")
    return schema


_BOOTSTRAP_COLUMNS = (
    "id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1), "
    "origin VARCHAR NOT NULL CHECK (origin IN ('empty', 'adopted'))"
)


def record_origin(conn: Connection, origin: Literal["empty", "adopted"]) -> None:
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    table = f"{schema}.foundation_bootstrap"
    conn.exec_driver_sql(f"CREATE TABLE {table} ({_BOOTSTRAP_COLUMNS})")
    conn.execute(
        text(f"INSERT INTO {table} (id, origin) VALUES (1, :origin)"),
        {"origin": origin},
    )


def _business_tables(conn: Connection) -> tuple[set[str], set[tuple[str, str]]]:
    """Inventory target tables and journal objects, excluding backend and extension objects."""
    if conn.dialect.name == "sqlite":
        objects = conn.exec_driver_sql(
            "SELECT type, name FROM main.sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*' AND type <> 'index'"
        )
    else:
        objects = conn.exec_driver_sql("""
            SELECT CASE WHEN c.relkind <> 'r' THEN c.relkind::text
                        WHEN c.relpersistence <> 'p' THEN 'non-permanent table'
                        WHEN c.relrowsecurity OR c.relforcerowsecurity THEN 'row-level security'
                        WHEN EXISTS (SELECT FROM pg_catalog.pg_rewrite r
                            WHERE r.ev_class = c.oid) THEN 'rewrite rule'
                        ELSE 'table' END, c.relname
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
            SELECT 'collation', c.collname FROM pg_catalog.pg_collation c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.collnamespace
            WHERE n.nspname = current_schema() AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_collation'::regclass AND d.objid = c.oid AND d.deptype = 'e')
            UNION ALL
            SELECT 'trigger', t.tgname FROM pg_catalog.pg_trigger t
            JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND NOT t.tgisinternal
              AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
        """)
    tables = set()
    journal_objects = set()
    for kind, name in objects:
        if kind in ("trigger", "function"):
            journal_objects.add((kind, name))
            continue
        if kind != "table":
            raise SchemaMismatch(f"Unexpected {kind}: {name}")
        tables.add(name)
    return tables, journal_objects


# Ignore SQLite's formatting and identifier delimiters, retaining literal values,
# token boundaries and every clause (including COLLATE and partial/expression indexes).
_SQLITE_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_SQLITE_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?(?:\*/|$)|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|[\w$]+|[^\s]""",
    re.DOTALL,
)


def _sqlite_definition(sql: str, identifiers: set[str]) -> tuple[str, ...]:
    tokens = []
    for match in _SQLITE_TOKEN.finditer(sql):
        token = match[0]
        if token.startswith(("--", "/*")):
            continue
        if token[0] in ('"', "`", "["):
            name = token[1:-1].replace(token[-1] * 2, token[-1]).translate(_SQLITE_CASE)
            if name in identifiers:
                token = name
        elif token[0] != "'":
            token = token.translate(_SQLITE_CASE)
        tokens.append(token)
    return tuple(tokens)


def _sqlite_structure(conn: Connection, table: str) -> tuple:
    columns = conn.exec_driver_sql(
        'SELECT name, upper(type), "notnull", dflt_value, pk, hidden '
        "FROM pragma_table_xinfo(?, 'main') ORDER BY cid",
        (table,),
    ).all()
    indexes = conn.exec_driver_sql(
        'SELECT i.name, i.origin, i."unique", i.partial, x.cid, x.desc, x.coll, x.key '
        "FROM pragma_index_list(?, 'main') i JOIN pragma_index_xinfo(i.name, 'main') x "
        "ORDER BY i.name, x.seqno",
        (table,),
    ).all()
    # The catalog represents plain columns and primary keys completely, whether
    # declared inline or as table constraints. Keep SQL for anything beyond that
    # grammar (e.g. CHECK, column COLLATE, conflict policies and table options).
    names = {table, *(c.name for c in columns), *(i.name for i in indexes)}
    names = {name.translate(_SQLITE_CASE) for name in names}
    plain = {"create", "table", "primary", "key", "not", "null", "(", ")", ","}
    plain.update(names)
    plain.update(c[1].translate(_SQLITE_CASE) for c in columns)
    complex_indexes = {i.name for i in indexes if i.partial or i.cid == -2}
    extra = {}
    for name, sql in conn.exec_driver_sql(
        "SELECT name, sql FROM main.sqlite_schema WHERE tbl_name=? AND sql IS NOT NULL", (table,)
    ):
        if name == table or name in complex_indexes:
            definition = _sqlite_definition(sql, names)
            if name != table or not plain.issuperset(definition):
                extra[name] = definition
    return columns, indexes, extra


@lru_cache
def _sqlite_reference() -> dict[str, tuple]:
    # Let the same SQLite library parse the frozen definitions, including implicit
    # PK indexes. The scratch database never shares a connection with the target.
    definitions = manifest("sqlite") | _ledger_definitions("sqlite")
    engine = create_engine("sqlite://", hide_parameters=True)
    try:
        with engine.connect() as conn:
            for spec in definitions.values():
                conn.exec_driver_sql("\n".join(spec["create_table"]))
                for index in spec["indexes"]:
                    conn.exec_driver_sql(index)
            return {name: _sqlite_structure(conn, name) for name in definitions}
    finally:
        engine.dispose()


def _verify_definitions(conn: Connection, expected: dict[str, TableDDL], schema: str) -> None:
    if conn.dialect.name == "sqlite":
        reference = _sqlite_reference()
        for name in expected:
            if _sqlite_structure(conn, name) != reference[name]:
                raise SchemaMismatch(f"DDL differs for {name}")
        return
    # SQLAlchemy's reflected DDL omits these constraint and index properties.
    # All primary keys in the frozen definitions are immediate and nondeferrable.
    drift = conn.execute(
        text("""
        SELECT c.relname FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = :schema AND c.relname = ANY(:tables) AND (
            EXISTS (SELECT FROM pg_catalog.pg_constraint k WHERE k.conrelid = c.oid
                    AND k.contype = 'p' AND (k.condeferrable OR k.condeferred))
            OR EXISTS (SELECT FROM pg_catalog.pg_index i WHERE i.indrelid = c.oid
                       AND NOT (i.indisvalid AND i.indisready AND i.indislive))
        ) LIMIT 1
    """),
        {"schema": schema, "tables": list(expected)},
    ).scalar_one_or_none()
    if drift is not None:
        raise SchemaMismatch(f"DDL differs for {drift}")
    metadata = MetaData(schema=schema)
    metadata.reflect(conn, only=list(expected))
    # Render the target's tables exactly as in the schema-independent manifest.
    dialect = copy(conn.dialect)
    dialect.identifier_preparer = dialect.preparer(dialect, omit_schema=True)
    for name, spec in expected.items():
        table = metadata.tables[f"{schema}.{name}"]
        ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
        indexes = sorted(str(CreateIndex(i).compile(dialect=dialect)) for i in table.indexes)
        if ddl != "\n".join(spec["create_table"]) or indexes != spec["indexes"]:
            raise SchemaMismatch(f"DDL differs for {name}")


def _ledger_definitions(dialect: str) -> dict[str, TableDDL]:
    version = [
        "CREATE TABLE alembic_version (",
        "\tversion_num VARCHAR(32) NOT NULL, ",
        "\tCONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)",
        ")",
    ]
    bootstrap = [f"CREATE TABLE foundation_bootstrap ({_BOOTSTRAP_COLUMNS})"]
    if dialect == "postgresql":
        # PostgreSQL stores IN as a typed ANY expression in its catalog.
        bootstrap = [
            "CREATE TABLE foundation_bootstrap (",
            "\tid INTEGER NOT NULL, ",
            "\torigin VARCHAR NOT NULL, ",
            "\tCONSTRAINT foundation_bootstrap_pkey PRIMARY KEY (id), ",
            "\tCONSTRAINT foundation_bootstrap_id_check CHECK (id = 1), ",
            "\tCONSTRAINT foundation_bootstrap_origin_check CHECK (origin::text = ANY "
            "(ARRAY['empty'::character varying, 'adopted'::character varying]::text[]))",
            ")",
        ]
    return {
        "alembic_version": {"create_table": version, "indexes": []},
        "foundation_bootstrap": {"create_table": bootstrap, "indexes": []},
    }


def inspect_state(conn: Connection, scripts: ScriptDirectory) -> tuple[str | None, bool]:
    """Return current revision and whether this is an exact unversioned legacy DB."""
    tables, journal_objects = _business_tables(conn)
    if journal_objects and not _METADATA <= tables:
        raise SchemaMismatch("Unexpected trigger or function on an unversioned schema")
    if not tables:
        return None, False
    expected = manifest(conn.dialect.name)
    schema = target_schema(conn)
    if tables == expected.keys():
        _verify_definitions(conn, expected, schema)
        return None, True

    if not _METADATA <= tables:
        raise SchemaMismatch("Incomplete legacy schema or migration ledger")
    _verify_definitions(conn, _ledger_definitions(conn.dialect.name), schema)
    quoted_schema = conn.dialect.identifier_preparer.quote_schema(schema)
    revisions = (
        conn.exec_driver_sql(f"SELECT version_num FROM {quoted_schema}.alembic_version")
        .scalars()
        .all()
    )
    if len(revisions) != 1 or revisions[0] not in {r.revision for r in scripts.walk_revisions()}:
        raise SchemaMismatch("Expected one recognized current revision")
    origins = conn.exec_driver_sql(
        f"SELECT id, origin FROM {quoted_schema}.foundation_bootstrap"
    ).all()
    if len(origins) != 1 or origins[0] not in ((1, "empty"), (1, "adopted")):
        raise SchemaMismatch("Invalid bootstrap origin")
    expected_objects: set[tuple[str, str]] = set()
    if revisions[0] != _BASE:
        for table in ("team", "actor"):
            if conn.dialect.name == "sqlite":
                expected_objects.update(
                    ("trigger", f"journal_{table}_{op}") for op in ("insert", "update", "delete")
                )
            else:
                expected_objects.update(
                    (kind, f"journal_{table}") for kind in ("trigger", "function")
                )
    has_project_ids = revisions[0] not in {
        _BASE, "0002_directory", "0003_users", "0004_auth_state", "0004_domain_proof",
        "0004_founder_receipts",
    }
    if has_project_ids:
        expected_objects.add(("trigger", "register_project_id"))
        if conn.dialect.name == "postgresql":
            expected_objects.add(("function", "register_project_id"))
    if journal_objects != expected_objects:
        raise SchemaMismatch("Unexpected trigger or function inventory at current revision")
    if revisions[0] != _BASE:
        additions = {"foundation_state", "project_team", "project_actor", "directory_journal"}
        if revisions[0] != "0002_directory":
            additions.update({"users", "linked_identities", "project_memberships"})
        if revisions[0] not in {"0002_directory", "0003_users"}:
            additions.add("auth_state")
        if has_project_ids:
            additions.add("project_id_registry")
        applied = {r.revision for r in scripts.iterate_revisions(revisions[0], "base")}
        if "0009_events" in applied:
            additions.update({"thread_events", "event_sources"})
        if "0008_rooms_threads" in applied:
            additions.update({"room_memberships", "threads"})
        if "0007_raw_intents" in applied:
            additions.add("raw_upload_intent")
        if "0006_jobs" in applied:
            additions.update({"jobs", "job_receipts", "schedule_cursors"})
        if "0005_audit" in applied:
            additions.add("project_audit")
        if tables != expected.keys() | _METADATA | additions:
            raise SchemaMismatch(f"Unexpected table set at {revisions[0]}")
    if revisions[0] == _BASE:
        if tables != expected.keys() | _METADATA:
            raise SchemaMismatch("Unexpected table set at baseline revision")
        _verify_definitions(conn, expected, schema)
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
    ctx.opts["fresh_install"] = current is None and not adopted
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


def require_head_connection(conn: Connection) -> None:
    scripts = ScriptDirectory.from_config(_config())
    _lock(conn, read_only=True)
    current, _ = inspect_state(conn, scripts)
    if current is None or current != scripts.get_current_head():
        raise SchemaMismatch("Database must be migrated to the packaged head")


def require_head(engine: Engine) -> None:
    with engine.begin() as conn:
        require_head_connection(conn)
