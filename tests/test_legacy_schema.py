"""Check the unversioned server fixture against the schema captured at v0.7.9."""

import hashlib
import json
import subprocess
import sys

from manthana.agent.store import tables as agent_tables
from sqlalchemy import JSON, Boolean, Engine, MetaData, inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

# SHA-256 of reflected DDL from databases initialized by the v0.7.9 tag (35c6ab0).
RELEASE_FINGERPRINT = {
    "sqlite": "aa336801bb6f083902bee4dbad8b58f28279bbbc04ee7340916850e6fc39d796",
    "postgresql": "e3340ddeeaf31e385a8b6aeb0556d248e263a94bb28b81ac8c4d136ca46e5d0e",
}


def test_legacy_schema_matches_release(legacy_db: Engine) -> None:
    legacy_tables = MetaData()
    legacy_tables.reflect(legacy_db)
    assert len(legacy_tables.tables) == 24

    for model_name in agent_tables.__all__:
        assert getattr(agent_tables, model_name).__tablename__ not in legacy_tables.tables

    ddl = {
        name: [
            str(CreateTable(table).compile(legacy_db)).strip(),
            sorted(str(CreateIndex(index).compile(legacy_db)) for index in table.indexes),
        ]
        for name, table in legacy_tables.tables.items()
    }
    fingerprint = hashlib.sha256(json.dumps(ddl, sort_keys=True).encode()).hexdigest()
    assert fingerprint == RELEASE_FINGERPRINT[legacy_db.dialect.name]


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
                "SELECT o.id, i.id, i.role, t.id, a.id, v.code, v.uses_left FROM org o "
                "JOIN identity i ON i.org_id = o.id "
                "JOIN team t ON t.org_id = o.id "
                "JOIN actor a ON a.org_id = o.id AND a.team_id = t.id "
                "JOIN invite v ON v.org_id = o.id AND v.team_id = t.id AND v.actor = a.id"
            )
        ).one() == (
            "legacy-org",
            "google:legacy-founder",
            "founder",
            "legacy-team",
            "engineer@example.org",
            "legacy-invite",
            1,
        )
        compaction = db.execute(
            text(
                "SELECT id, released, data FROM released_compaction "
                "WHERE org_id = 'legacy-org' AND team_id = 'legacy-team' "
                "AND actor = 'engineer@example.org'"
            ).columns(released=Boolean, data=JSON)
        ).one()
        assert compaction.id == "legacy-org::legacy-digest"
        assert compaction.released is True
        assert compaction.data["id"] == "legacy-digest"
        assert compaction.data["released"] is True
