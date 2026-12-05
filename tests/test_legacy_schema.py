"""Check the unversioned server fixture against the schema captured at v0.7.9."""

import json
import subprocess
import sys
from pathlib import Path

from manthana.agent.store import tables as agent_tables
from sqlalchemy import Engine, MetaData, inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

MANIFEST = Path(__file__).parent / "fixtures" / "v079_server_schema.json"


def test_legacy_schema_matches_release(legacy_db: Engine) -> None:
    expected = json.loads(MANIFEST.read_text())[legacy_db.dialect.name]
    legacy_tables = MetaData()
    legacy_tables.reflect(legacy_db)
    assert len(legacy_tables.tables) == 24
    assert set(legacy_tables.tables) == set(expected)

    for model_name in agent_tables.__all__:
        assert getattr(agent_tables, model_name).__tablename__ not in legacy_tables.tables

    for name, table in legacy_tables.tables.items():
        # Compiling the reflected table preserves column types/order, nullability,
        # SQL defaults, ordered PKs, unique constraints and foreign keys.
        ddl = str(CreateTable(table).compile(legacy_db)).strip()
        assert ddl.splitlines() == expected[name]["create_table"]
        assert (
            sorted(str(CreateIndex(i).compile(legacy_db)) for i in table.indexes)
            == expected[name]["indexes"]
        )


def test_connections_share_private_database(db_engine: Engine) -> None:
    with db_engine.connect() as writer, db_engine.connect() as reader:
        assert writer.connection.driver_connection is not reader.connection.driver_connection
        assert inspect(writer).get_table_names() == []
        if db_engine.dialect.name == "postgresql":
            schema = writer.scalar(text("SELECT current_schema()"))
            assert isinstance(schema, str) and schema.startswith("manthana_test_")
            assert reader.scalar(text("SELECT current_schema()")) == schema
        writer.exec_driver_sql("CREATE TABLE connection_probe (n INTEGER)")
        writer.exec_driver_sql("INSERT INTO connection_probe VALUES (79)")
        writer.commit()
        assert reader.scalar(text("SELECT n FROM connection_probe")) == 79

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """import os
from sqlalchemy import create_engine
engine = create_engine(os.environ['MANTHANA_SERVER_DB_URL'])
with engine.connect() as conn:
    print(conn.exec_driver_sql('SELECT n FROM connection_probe').scalar_one())
""",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert child.stdout.strip() == "79"


def test_legacy_sentinels(legacy_db: Engine) -> None:
    with legacy_db.connect() as db:
        assert db.execute(
            text(
                "SELECT o.id, i.id, i.role, v.code, v.uses_left, c.id FROM org o "
                "JOIN identity i ON i.org_id = o.id JOIN invite v ON v.org_id = o.id "
                "JOIN released_compaction c ON c.org_id = o.id"
            )
        ).one() == (
            "legacy-org",
            "google:legacy-founder",
            "founder",
            "legacy-invite",
            1,
            "legacy-org::legacy-digest",
        )
