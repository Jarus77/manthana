"""Isolated database fixtures for server migration tests.

legacy_db contains legacy-org, team legacy-team, capture actor engineer@example.org,
founder google:legacy-founder, a single-use legacy-invite, and the released
legacy-digest. The fixture replays v0.7.9 DDL independently of current ORM metadata.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

import pytest
from manthana.server.db import create_db_engine
from manthana.server.migrations.runner import migrate
from manthana.server.store import ServerStore
from sqlalchemy import JSON, URL, Engine, bindparam, create_engine, make_url, text
from sqlalchemy.schema import CreateSchema, DropSchema


@contextmanager
def _private_postgres() -> Iterator[URL]:
    configured = os.environ.get("MANTHANA_TEST_POSTGRES_URL")
    if configured is None:
        pytest.skip("set MANTHANA_TEST_POSTGRES_URL to run the PostgreSQL lane")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql":
        pytest.fail("MANTHANA_TEST_POSTGRES_URL must point to PostgreSQL")
    admin = create_engine(url, connect_args={"connect_timeout": 5})
    schema = f"manthana_test_{uuid4().hex}"
    try:
        with admin.begin() as db:
            db.execute(CreateSchema(schema))
        try:
            yield url.update_query_dict({"options": f"-csearch_path={schema}"})
        finally:
            with admin.begin() as db:
                db.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
                db.execute(DropSchema(schema, cascade=True))
    finally:
        admin.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def db_engine(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    """An empty private database. Child processes inherit the same scoped server URL."""
    sqlite_url = URL.create("sqlite", database=str(tmp_path / "server.sqlite"))
    database = _private_postgres() if request.param == "postgresql" else nullcontext(sqlite_url)
    with database as url:
        scoped_url = url.render_as_string(hide_password=False)
        engine = create_db_engine(scoped_url)
        try:
            # Each fixture owns all writers in its isolated database.
            monkeypatch.setenv("MANTHANA_PROJECT_ID_MIGRATION", "deletes-drained")
            monkeypatch.setenv("MANTHANA_SERVER_DB_URL", scoped_url)
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def head_store(db_engine: Engine) -> ServerStore:
    migrate(db_engine)
    return ServerStore(db_engine)


@pytest.fixture
def legacy_db(db_engine: Engine) -> Engine:
    manifest = Path(__file__).parent / "fixtures" / "v079_server_schema.json"
    tables = json.loads(manifest.read_text())[db_engine.dialect.name]
    timestamp = "2026-01-01T00:00:00+00:00"
    digest = {
        "id": "legacy-digest",
        "session_id": "legacy-session",
        "kind": "engineering",
        "actor": "engineer@example.org",
        "project": "legacy-project",
        "surface": "codex",
        "started_at": timestamp,
        "ended_at": timestamp,
        "duration_seconds": 0,
        "task_intent": "Check the migration fixture",
        "approach": "Inspect the schema",
        "outcome": "success",
        "released": True,
        "released_at": timestamp,
    }
    with db_engine.begin() as db:
        for table in tables.values():
            db.exec_driver_sql("\n".join(table["create_table"]))
            for index in table["indexes"]:
                db.exec_driver_sql(index)
        db.execute(
            text("INSERT INTO org VALUES ('legacy-org', 'Legacy Org', :ts)"), {"ts": timestamp}
        )
        db.exec_driver_sql("INSERT INTO team VALUES ('legacy-team', 'legacy-org', 'Engineering')")
        db.exec_driver_sql(
            "INSERT INTO actor VALUES ('engineer@example.org', 'legacy-org', 'legacy-team', NULL)"
        )
        db.execute(
            text(
                "INSERT INTO identity VALUES ('google:legacy-founder', 'founder@example.org', "
                "'legacy-org', 'founder', 'Legacy Founder', :ts)"
            ),
            {"ts": timestamp},
        )
        db.execute(
            text(
                "INSERT INTO invite VALUES ('legacy-invite', 'legacy-org', 'legacy-team', "
                "'engineer@example.org', 1, '2099-01-01T00:00:00+00:00', :ts, NULL)"
            ),
            {"ts": timestamp},
        )
        db.execute(
            text(
                "INSERT INTO released_compaction "
                "(id, org_id, team_id, actor, project, surface, outcome, started_at, kind, "
                "released, data) VALUES ('legacy-org::legacy-digest', 'legacy-org', 'legacy-team', "
                ":actor, :project, :surface, :outcome, :started_at, :kind, TRUE, :data)"
            ).bindparams(bindparam("data", type_=JSON)),
            {**digest, "data": digest},
        )
    return db_engine


def run_pending_jobs(store, config=None) -> int:
    """Stand-in for the worker process: run every queued job now, in this thread."""
    from manthana.server import ServerConfig
    from manthana.server import worker as worker_mod
    from manthana.server.jobs import open_queue
    from manthana.server.storage import make_object_store

    config = config or ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    queue = open_queue(store.engine)
    ran = 0
    while (lease := queue.claim("test-worker")) is not None:
        worker_mod._handle(queue, lease, store, config, make_object_store(config),
                           lambda: False)
        ran += 1
    return ran


@contextmanager
def background_worker(store, config=None, *, seconds: float = 10.0):
    """Run queued jobs on a thread while a test makes a request that waits for them."""
    import threading
    import time

    stop = threading.Event()

    def loop() -> None:
        deadline = time.monotonic() + seconds
        while not stop.is_set() and time.monotonic() < deadline:
            if not run_pending_jobs(store, config):
                time.sleep(0.05)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=seconds)


def app_state(client):
    """The app's settings and store, so a test worker uses exactly what the API does."""
    return getattr(client.app, "state")  # noqa: B009 - TestClient types .app loosely
