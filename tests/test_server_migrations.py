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
from sqlalchemy import Connection, Engine, MetaData, create_engine, event, inspect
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


def test_programmatic_downgrade_leaves_legacy_unversioned(legacy_db: Engine):
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(CONFIG))
    with legacy_db.begin() as db:
        cfg.attributes["connection"] = db
        with pytest.raises(SchemaMismatch):
            command.downgrade(cfg, BASELINE)
    tables = inspect(legacy_db).get_table_names()
    assert "alembic_version" not in tables
    assert "foundation_bootstrap" not in tables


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


def test_temporary_ledgers_cannot_shadow_persistent_bootstrap(db_engine: Engine):
    if db_engine.dialect.name != "sqlite":
        pytest.skip("sqlite-specific schema behavior")
    with db_engine.begin() as db:
        db.exec_driver_sql("CREATE TEMP TABLE alembic_version (version_num VARCHAR(32))")
        db.exec_driver_sql("CREATE TEMP TABLE foundation_bootstrap (id INTEGER, origin VARCHAR)")
        assert upgrade_connection(db, BASELINE) == BASELINE
        # Keep the shadows present during a second inspection of the stamped database.
        assert upgrade_connection(db, BASELINE) == BASELINE
        for ledger in ("alembic_version", "foundation_bootstrap"):
            assert db.exec_driver_sql(f"SELECT * FROM temp.{ledger}").all() == []
    db_engine.dispose()
    with db_engine.connect() as db:
        assert db.exec_driver_sql("SELECT * FROM main.alembic_version").all() == [(BASELINE,)]
        assert db.exec_driver_sql("SELECT * FROM main.foundation_bootstrap").all() == [(1, "empty")]


def test_adopt_equivalent_quoted_ddl(legacy_db: Engine):
    with legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO org_quota VALUES ('legacy-org', 125)")
        db.exec_driver_sql("ALTER TABLE org_quota RENAME TO old_quota")
        db.exec_driver_sql("ALTER TABLE old_quota RENAME TO org_quota")
        db.exec_driver_sql("DROP INDEX ix_identity_role")
        db.exec_driver_sql('CREATE INDEX "ix_identity_role" ON "identity" ( "role" )')
    assert migrate(legacy_db, BASELINE) == BASELINE
    with legacy_db.connect() as db:
        assert db.exec_driver_sql("SELECT * FROM org_quota").one() == ("legacy-org", 125)
        assert db.exec_driver_sql("SELECT origin FROM foundation_bootstrap").one() == ("adopted",)


def test_adopt_equivalent_inline_primary_key(legacy_db: Engine):
    if legacy_db.dialect.name != "sqlite":
        pytest.skip("SQLite stores the inline primary key spelling")
    with legacy_db.begin() as db:
        db.exec_driver_sql("DROP TABLE org_quota")
        db.exec_driver_sql(
            "CREATE TABLE org_quota (org_id VARCHAR NOT NULL PRIMARY KEY, monthly_cap_usd FLOAT)"
        )
        db.exec_driver_sql("INSERT INTO org_quota VALUES ('legacy-org', 125)")
    assert migrate(legacy_db, BASELINE) == BASELINE
    with legacy_db.connect() as db:
        assert db.exec_driver_sql("SELECT * FROM org_quota").one() == ("legacy-org", 125)


@pytest.mark.parametrize(
    "index", ["(role COLLATE NOCASE)", "(role) WHERE role <> ''", "(lower(role))"]
)
def test_sqlite_index_semantics_must_match(legacy_db: Engine, index: str):
    if legacy_db.dialect.name != "sqlite":
        pytest.skip("sqlite-specific schema behavior")
    with legacy_db.begin() as db:
        db.exec_driver_sql("DROP INDEX ix_identity_role")
        db.exec_driver_sql(f"CREATE INDEX ix_identity_role ON identity {index}")
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    assert "alembic_version" not in inspect(legacy_db).get_table_names()


@pytest.mark.parametrize(
    "table, definition, row",
    [
        (
            "alembic_version",
            "version_num VARCHAR(64) NOT NULL, "
            "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)",
            "'0001_v079'",
        ),
        (
            "foundation_bootstrap",
            "id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1), "
            "origin VARCHAR CHECK (origin IN ('empty', 'adopted'))",
            "1, 'adopted'",
        ),
        (
            "foundation_bootstrap",
            "id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1), origin VARCHAR NOT NULL",
            "1, 'adopted'",
        ),
        (
            "foundation_bootstrap",
            "id INTEGER NOT NULL PRIMARY KEY, origin VARCHAR NOT NULL "
            "CHECK (origin IN ('empty', 'adopted'))",
            "1, 'adopted'",
        ),
    ],
)
def test_refuse_malformed_ledger_with_valid_row(
    db_engine: Engine, table: str, definition: str, row: str
):
    migrate(db_engine, BASELINE)
    with db_engine.begin() as db:
        db.exec_driver_sql(f"DROP TABLE {table}")
        db.exec_driver_sql(f"CREATE TABLE {table} ({definition})")
        db.exec_driver_sql(f"INSERT INTO {table} VALUES ({row})")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        require_head(db_engine)
    with pytest.raises(SchemaMismatch):
        migrate(db_engine)
    with db_engine.connect() as db:
        assert snapshot(db) == before


@pytest.mark.parametrize(
    "alter", ["SET UNLOGGED", "ENABLE ROW LEVEL SECURITY", "FORCE ROW LEVEL SECURITY"]
)
def test_postgres_refuses_table_attribute_drift(legacy_db: Engine, alter: str):
    if legacy_db.dialect.name != "postgresql":
        pytest.skip("postgresql-specific schema behavior")
    with legacy_db.begin() as db:
        db.exec_driver_sql(f"ALTER TABLE org_quota {alter}")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    with legacy_db.connect() as db:
        assert snapshot(db) == before


def test_postgres_refuses_schema_containing_only_collation(db_engine: Engine):
    if db_engine.dialect.name != "postgresql":
        pytest.skip("postgresql-specific schema behavior")
    with db_engine.begin() as db:
        db.exec_driver_sql('CREATE COLLATION unrelated FROM pg_catalog."C"')
        oid = db.exec_driver_sql("SELECT 'unrelated'::regcollation::oid").scalar_one()
    with pytest.raises(SchemaMismatch):
        migrate(db_engine)
    with db_engine.connect() as db:
        assert inspect(db).get_table_names() == []
        assert db.exec_driver_sql("SELECT 'unrelated'::regcollation::oid").scalar_one() == oid


def test_sqlite_temp_identity_cannot_capture_baseline_indexes(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MANTHANA_PROJECT_ID_MIGRATION", "deletes-drained")
    engine = create_engine(f"sqlite:///{tmp_path / 'shadow.sqlite'}")
    try:
        with engine.connect() as db:
            db.exec_driver_sql("CREATE TEMP TABLE identity (email, org_id, role)")
            assert upgrade_connection(db, BASELINE) == BASELINE
            db.commit()
            assert (
                db.exec_driver_sql("SELECT name FROM temp.sqlite_schema WHERE type = 'index'").all()
                == []
            )
            assert set(
                db.exec_driver_sql(
                    "SELECT name FROM main.sqlite_schema WHERE type = 'index' "
                    "AND tbl_name = 'identity' AND sql IS NOT NULL"
                ).scalars()
            ) == {"ix_identity_email", "ix_identity_org_id", "ix_identity_role"}
        with pytest.raises(SchemaMismatch):
            require_head(engine)
        migrate(engine)
        require_head(engine)
    finally:
        engine.dispose()


def test_postgres_refuses_deferrable_primary_key(legacy_db: Engine):
    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL constraint catalog")
    with legacy_db.begin() as db:
        db.exec_driver_sql(
            "ALTER TABLE identity DROP CONSTRAINT identity_pkey, "
            "ADD CONSTRAINT identity_pkey PRIMARY KEY (id) DEFERRABLE INITIALLY IMMEDIATE"
        )
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    with legacy_db.connect() as db:
        assert snapshot(db) == before
        assert "alembic_version" not in inspect(db).get_table_names()


def test_postgres_refuses_invalid_index(legacy_db: Engine):
    from sqlalchemy.exc import OperationalError

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrent index build")
    with legacy_db.begin() as db:
        db.exec_driver_sql("DROP INDEX ix_identity_role")
    # A writer blocks the concurrent build after PostgreSQL registers the index.
    with legacy_db.begin() as writer, legacy_db.connect() as builder:
        writer.exec_driver_sql("LOCK TABLE identity IN ROW EXCLUSIVE MODE")
        builder.execution_options(isolation_level="AUTOCOMMIT")
        builder.exec_driver_sql("SET lock_timeout = '250ms'")
        with pytest.raises(OperationalError, match="lock timeout"):
            builder.exec_driver_sql("CREATE INDEX CONCURRENTLY ix_identity_role ON identity (role)")
        builder.exec_driver_sql("RESET lock_timeout")
    with legacy_db.connect() as db:
        assert (
            db.exec_driver_sql(
                "SELECT indisvalid FROM pg_catalog.pg_index "
                "WHERE indexrelid = 'ix_identity_role'::regclass"
            ).scalar_one()
            is False
        )
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    assert "alembic_version" not in inspect(legacy_db).get_table_names()


def test_postgres_refuses_rewrite_rule(legacy_db: Engine):
    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL rewrite rules")
    with legacy_db.begin() as db:
        db.exec_driver_sql("CREATE RULE keep_org AS ON DELETE TO org DO INSTEAD NOTHING")
        before = snapshot(db)
    with pytest.raises(SchemaMismatch):
        migrate(legacy_db)
    with legacy_db.connect() as db:
        assert snapshot(db) == before
        assert (
            db.exec_driver_sql(
                "SELECT rulename FROM pg_catalog.pg_rewrite WHERE ev_class = 'org'::regclass"
            ).scalar_one()
            == "keep_org"
        )


def test_sqlite_read_only_head_inspection(tmp_path: Path):
    path = tmp_path / "readonly.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    try:
        migrate(engine)
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA query_only = ON")
        require_head(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("mode", ["rw", "ro"])
def test_sqlite_read_only_cli_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str):
    path = tmp_path / "current.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    monkeypatch.setenv(
        "MANTHANA_SERVER_DB_URL", f"sqlite:///file:{path}?mode={mode}&uri=true&timeout=0"
    )
    try:
        migrate(engine)
        with engine.begin() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            current = cli("current")
            current.check_returncode()
            assert current.stdout.strip() == f"{package_head()} (head)"
    finally:
        engine.dispose()


def test_verbose_current_omits_connection_url(db_engine: Engine, monkeypatch: pytest.MonkeyPatch):
    head = migrate(db_engine)
    sentinel = "private-query-value"
    url = db_engine.url.update_query_dict({"application_name": sentinel})
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", url.render_as_string(hide_password=False))
    current = cli("current", "--verbose")
    current.check_returncode()
    assert f"Rev: {head} (head)" in current.stdout
    for output in (current.stdout, current.stderr):
        assert sentinel not in output
        assert "://" not in output


def test_cli_engine_configuration_error_omits_url_secrets(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        "MANTHANA_SERVER_DB_URL",
        "sqlite://private-user:private-password@localhost/db?token=private-query",
    )
    result = cli("upgrade", "head")
    assert result.returncode != 0
    for output in (result.stdout, result.stderr):
        for secret in ("private-user", "private-password", "private-query"):
            assert secret not in output
    assert "MANTHANA_SERVER_DB_URL" in result.stdout + result.stderr
