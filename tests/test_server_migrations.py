"""Adoption and atomicity of the packaged server migrations."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from manthana.server.migrations.runner import (
    SchemaMismatch,
    migrate,
    require_head,
    upgrade_connection,
)
from sqlalchemy import Connection, Engine, MetaData, event, inspect
from sqlalchemy.schema import CreateIndex, CreateTable

BASELINE = "0001_v079"
CONFIG = Path(__file__).resolve().parents[1] / "server" / "alembic.ini"
ORACLE = Path(__file__).parent / "fixtures" / "v079_server_schema.json"


def cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(CONFIG), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def package_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(Config(str(CONFIG))).get_current_head()
    assert head
    return head


def snapshot(db: Connection) -> dict:
    metadata = MetaData()
    metadata.reflect(db)
    return {
        name: (
            str(CreateTable(table).compile(db)),
            sorted(str(CreateIndex(i).compile(db)) for i in table.indexes),
            [tuple(row) for row in db.execute(table.select())],
        )
        for name, table in metadata.tables.items()
    }


def test_empty_baseline_matches_oracle_and_reaches_head(db_engine: Engine):
    with pytest.raises(SchemaMismatch):
        require_head(db_engine)
    assert migrate(db_engine, BASELINE) == BASELINE
    with db_engine.connect() as db:
        state = snapshot(db)
        assert state.pop("foundation_bootstrap")[2] == [(1, "empty")]
        assert state.pop("alembic_version")[2] == [(BASELINE,)]
        oracle = json.loads(ORACLE.read_text())[db.dialect.name]
        assert {k: (t.strip(), i) for k, (t, i, _) in state.items()} == {
            k: ("\n".join(v["create_table"]), v["indexes"]) for k, v in oracle.items()
        }
    assert migrate(db_engine) == migrate(db_engine) == package_head()
    require_head(db_engine)


def test_adopt_legacy_and_preserve_rows(legacy_db: Engine):
    with legacy_db.connect() as db:
        before = snapshot(db)
    assert migrate(legacy_db, BASELINE) == BASELINE
    assert migrate(legacy_db, BASELINE) == BASELINE
    with legacy_db.connect() as db:
        after = snapshot(db)
        assert after.pop("foundation_bootstrap")[2] == [(1, "adopted")]
        assert after.pop("alembic_version")[2] == [(BASELINE,)]
        assert after == before
    assert migrate(legacy_db) == package_head()


@pytest.mark.parametrize("drift", ["missing", "pk", "index", "table", "view"])
def test_refuse_drift_without_changes(legacy_db: Engine, drift: str):
    with legacy_db.begin() as db:
        if drift == "missing":
            db.exec_driver_sql("DROP TABLE org_quota")
        elif drift == "pk":
            db.exec_driver_sql("ALTER TABLE org_quota RENAME TO previous_quota")
            db.exec_driver_sql("CREATE TABLE org_quota AS SELECT * FROM previous_quota")
            db.exec_driver_sql("DROP TABLE previous_quota")
        elif drift == "index":
            db.exec_driver_sql("DROP INDEX ix_identity_role")
            db.exec_driver_sql("CREATE INDEX ix_identity_role ON identity (display_name)")
        elif drift == "table":
            db.exec_driver_sql("CREATE TABLE unrelated (id INTEGER)")
        else:
            db.exec_driver_sql("CREATE VIEW extra_view AS SELECT * FROM org")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    with legacy_db.connect() as db:
        assert snapshot(db) == before
        if drift == "view":
            assert inspect(db).get_view_names() == ["extra_view"]


@pytest.mark.parametrize(
    "problem", ["unknown", "multiple", "empty", "origin", "drift", "downgrade"]
)
def test_refuse_inconsistent_revision_or_downgrade(legacy_db: Engine, problem: str):
    migrate(legacy_db, BASELINE)
    with legacy_db.begin() as db:
        if problem == "unknown":
            db.exec_driver_sql("UPDATE alembic_version SET version_num = 'unknown'")
        elif problem == "multiple":
            db.exec_driver_sql("INSERT INTO alembic_version VALUES ('unknown')")
        elif problem == "empty":
            db.exec_driver_sql("DELETE FROM alembic_version")
        elif problem == "origin":
            db.exec_driver_sql("DELETE FROM foundation_bootstrap")
        elif problem == "drift":
            db.exec_driver_sql("DROP INDEX ix_identity_role")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db, "base" if problem == "downgrade" else BASELINE)
    with legacy_db.connect() as db:
        assert snapshot(db) == before


def test_unrelated_database(db_engine: Engine):
    with db_engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE unrelated (id INTEGER)")
        db.exec_driver_sql("INSERT INTO unrelated VALUES (79)")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(db_engine)
    with db_engine.connect() as db:
        assert snapshot(db) == before


def test_concurrent_bootstrap(db_engine: Engine):
    ready = Barrier(2, timeout=5)

    def run():
        with db_engine.begin() as db:
            ready.wait()
            return upgrade_connection(db, BASELINE)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        assert [future.result(timeout=20) for future in futures] == [BASELINE, BASELINE]
    with db_engine.connect() as db:
        assert db.exec_driver_sql("SELECT origin FROM foundation_bootstrap").scalars().all() == [
            "empty"
        ]


def test_failure_after_stamp_rolls_back(legacy_db: Engine):
    with legacy_db.connect() as db:
        before = snapshot(db)

    def fail_after_stamp(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO") and "alembic_version" in statement:
            raise RuntimeError("injected after stamp")

    event.listen(legacy_db, "after_cursor_execute", fail_after_stamp)
    try:
        with pytest.raises(RuntimeError, match="injected after stamp"):
            migrate(legacy_db)
    finally:
        event.remove(legacy_db, "after_cursor_execute", fail_after_stamp)
    with legacy_db.connect() as db:
        assert snapshot(db) == before
    assert migrate(legacy_db) == package_head()


def test_upgrade_obeys_caller_rollback(legacy_db: Engine):
    with legacy_db.connect() as db:
        before = snapshot(db)
        db.exec_driver_sql("UPDATE org SET name = 'pending'")
        assert upgrade_connection(db, BASELINE) == BASELINE
        db.rollback()
        assert snapshot(db) == before


def test_direct_cli_adopts_once_and_reports_current(legacy_db: Engine):
    head = package_head()
    assert cli("heads").stdout.strip() == f"{head} (head)"
    for _ in range(2):
        cli("upgrade", "head").check_returncode()
    current = cli("current")
    current.check_returncode()
    assert current.stdout.strip() == f"{head} (head)"
    with legacy_db.connect() as db:
        assert db.exec_driver_sql("SELECT name FROM org").scalar_one() == "Legacy Org"
        assert (
            db.exec_driver_sql("SELECT origin FROM foundation_bootstrap").scalar_one() == "adopted"
        )


def test_direct_cli_refuses_partial_database(legacy_db: Engine):
    with legacy_db.begin() as db:
        db.exec_driver_sql("DROP TABLE org_quota")
        before = snapshot(db)
    assert cli("upgrade", "head").returncode != 0
    with legacy_db.connect() as db:
        assert snapshot(db) == before


def test_alembic_uses_supplied_connection(legacy_db: Engine, monkeypatch: pytest.MonkeyPatch):
    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv("MANTHANA_SERVER_DB_URL")
    cfg = Config(str(CONFIG))
    with legacy_db.connect() as db:
        before = snapshot(db)
        cfg.attributes["connection"] = db
        command.upgrade(cfg, BASELINE)
        assert (
            db.exec_driver_sql("SELECT origin FROM foundation_bootstrap").scalar_one() == "adopted"
        )
        db.rollback()
        assert snapshot(db) == before


def test_ignore_other_schemas(db_engine: Engine):
    with db_engine.connect() as db:
        if db.dialect.name == "sqlite":
            schema, other = "main", "other"
            db.exec_driver_sql("ATTACH ':memory:' AS other")
        else:
            schema = db.exec_driver_sql("SELECT current_schema()").scalar_one()
            other = f"{schema}_other"
            db.exec_driver_sql(f'CREATE SCHEMA "{other}"')
        db.exec_driver_sql(f'CREATE TABLE "{other}".alembic_version (version_num VARCHAR)')
        db.exec_driver_sql(f"""INSERT INTO "{other}".alembic_version VALUES ('unrelated')""")
        if db.dialect.name == "postgresql":
            db.exec_driver_sql(f'SET LOCAL search_path = "{schema}", "{other}"')
        assert upgrade_connection(db, BASELINE) == BASELINE
        assert db.exec_driver_sql(f'SELECT * FROM "{other}".alembic_version').scalar_one() == (
            "unrelated"
        )
        assert db.exec_driver_sql(f'SELECT * FROM "{schema}".alembic_version').scalar_one() == (
            BASELINE
        )
        # Both schemas' test writes belong to this outer transaction.
        db.rollback()


def test_refuse_schema_without_business_tables(db_engine: Engine):
    with db_engine.begin() as db:
        if db.dialect.name == "postgresql":
            db.exec_driver_sql("CREATE TYPE unrelated AS ENUM ('existing')")
        else:
            db.exec_driver_sql("CREATE VIEW unrelated AS SELECT 1")
    with pytest.raises(SchemaMismatch):
        migrate(db_engine)
    assert inspect(db_engine).get_table_names() == []


def test_sqlite_deferred_transaction_locks_before_inspection(tmp_path: Path):
    import sqlite3

    from sqlalchemy import create_engine

    path = tmp_path / "deferred.db"
    engine = create_engine(f"sqlite:///{path}")
    attempted = False

    def probe_write_lock(conn, cursor, statement, parameters, context, executemany):
        nonlocal attempted
        if attempted or "FROM main.sqlite_schema" not in statement:
            return
        attempted = True
        contender = sqlite3.connect(path, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                contender.execute("BEGIN IMMEDIATE")
        finally:
            contender.close()

    event.listen(engine, "before_cursor_execute", probe_write_lock)
    try:
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA main.user_version = 79")
        with engine.begin() as db:
            db.exec_driver_sql("BEGIN DEFERRED")
            assert upgrade_connection(db, BASELINE) == BASELINE
            assert db.exec_driver_sql("PRAGMA main.user_version").scalar_one() == 79
        assert attempted
    finally:
        engine.dispose()
