"""Persistent startup must validate the schema before serving or writing any DDL.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import re
import shutil
import subprocess
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
import uvicorn
from auth_helpers import named_founder_token
from fastapi.testclient import TestClient
from manthana.server import ServerStore, build_default_app, cli, create_app
from manthana.server.db import create_db_engine
from manthana.server.llm import MockProvider
from manthana.server.migrations.runner import SchemaMismatch, migrate, require_head
from manthana.server.storage import InMemoryObjectStore
from sqlalchemy import Engine, inspect
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def pilot_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in ("DB_URL", "JWT_SECRET", "ADMIN_TOKEN"):
        monkeypatch.delenv("MANTHANA_SERVER_" + key, raising=False)
    monkeypatch.setattr(cli, "_DEFAULT_DATA_DIR", tmp_path)


@pytest.fixture(autouse=True)
def uvicorn_run(monkeypatch: pytest.MonkeyPatch) -> Mock:
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    return run


def assert_launched_ready(run: Mock):
    run.assert_called_once()
    assert TestClient(run.call_args.args[0]).get("/readyz").status_code == 200


def configure(engine: Engine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "pilot-token")


def check_refused(engine: Engine, monkeypatch: pytest.MonkeyPatch):
    configure(engine, monkeypatch)
    before = inspect(engine).get_table_names()
    for command in ("serve", "doctor", "quickstart"):
        result = CliRunner().invoke(cli.app, [command])
        assert result.exit_code == 1, result.output
        assert "manthana-server migrate" in result.output
        assert inspect(engine).get_table_names() == before
    with pytest.raises(SchemaMismatch):
        build_default_app()
    assert inspect(engine).get_table_names() == before


def test_empty_persistent_startup(db_engine: Engine, monkeypatch: pytest.MonkeyPatch):
    check_refused(db_engine, monkeypatch)


def test_unversioned_legacy_startup(legacy_db: Engine, monkeypatch: pytest.MonkeyPatch):
    check_refused(legacy_db, monkeypatch)


def test_unknown_revision_startup(db_engine: Engine, monkeypatch: pytest.MonkeyPatch):
    migrate(db_engine)
    with db_engine.begin() as conn:
        conn.exec_driver_sql("UPDATE alembic_version SET version_num = 'unknown'")
    check_refused(db_engine, monkeypatch)
    with db_engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        assert version == "unknown"


def test_app_rejects_injected_unmigrated_store(db_engine: Engine):
    config = cli._resolve_config()
    with pytest.raises(SchemaMismatch):
        create_app(config, ServerStore(db_engine), InMemoryObjectStore(), MockProvider("{}"))
    assert inspect(db_engine).get_table_names() == []


def test_migrate_then_start(db_engine: Engine, monkeypatch: pytest.MonkeyPatch, uvicorn_run: Mock):
    configure(db_engine, monkeypatch)
    runner = CliRunner()
    for command in ("migrate", "migrate", "doctor", "serve"):
        result = runner.invoke(cli.app, [command])
        assert result.exit_code == 0, result.output
    require_head(db_engine)
    assert_launched_ready(uvicorn_run)
    assert TestClient(build_default_app()).get("/readyz").status_code == 200


@pytest.mark.parametrize(("args", "configured", "expected"), [
    ([], "", "http://127.0.0.1:9000"),
    ([], "https://public.example.org", "https://public.example.org"),
    (["--public-url", "https://cli.example.org/"], "https://public.example.org",
     "https://cli.example.org"),
    (["--tailscale"], "", "https://box.tail.example.org"),
])
def test_serve_accepts_posts_from_advertised_url(head_store, monkeypatch, uvicorn_run,
                                                args, configured, expected):
    configure(head_store.engine, monkeypatch)
    if configured:
        monkeypatch.setenv("MANTHANA_SERVER_PUBLIC_URL", configured)
    else:
        monkeypatch.delenv("MANTHANA_SERVER_PUBLIC_URL", raising=False)
    if "--tailscale" in args:
        monkeypatch.setattr(shutil, "which", lambda _: "/test/tailscale")
        monkeypatch.setattr(subprocess, "run", Mock())
        monkeypatch.setattr(cli, "_tailscale_public_url", lambda _: expected)
    head_store.create_org("pilot", "Pilot")
    token = named_founder_token(head_store, "x" * 40, "pilot")
    result = CliRunner().invoke(cli.app, ["serve", "--port", "9000", *args])
    assert result.exit_code == 0, result.output
    [advertised] = re.findall(r"console:\s+(\S+)/ui\s", result.output)
    assert advertised == expected
    client = TestClient(uvicorn_run.call_args.args[0], base_url=advertised)
    client.cookies.set("manthana_admin", token)
    response = client.post("/ui/invite", data={"org_id": "pilot"}, headers={"Origin": advertised})
    assert response.status_code == 200
    assert head_store.list_invites("pilot")


@pytest.mark.parametrize("partial", [False, True])
def test_quickstart_preserves_existing_pilot(tmp_path: Path, partial: bool):
    path = tmp_path / "manthana-server.db"
    path.touch()
    if partial:
        engine = create_db_engine(f"sqlite:///{path}")
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE sample (id INTEGER)")
        engine.dispose()
    original = path.read_bytes()
    result = CliRunner().invoke(cli.app, ["quickstart", "--data", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert path.read_bytes() == original


@pytest.mark.parametrize("env_secrets", [False, True], ids=["generated-secrets", "env-secrets"])
def test_only_quickstart_initializes_fresh_pilot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uvicorn_run: Mock, env_secrets: bool,
):
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    if env_secrets:
        monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
        monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "pilot-token")
    path = (workdir if env_secrets else tmp_path) / "manthana-server.db"
    runner = CliRunner()
    for command in ("serve", "doctor"):
        assert runner.invoke(cli.app, [command, "--data", str(tmp_path)]).exit_code == 1
        assert not path.exists()
    result = runner.invoke(cli.app, ["quickstart", "--data", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert_launched_ready(uvicorn_run)
    require_head(create_db_engine(f"sqlite:///{path}"))


@pytest.mark.parametrize(("args", "floor"), [([], 8), (["--k-anon", "6"], 6)])
def test_quickstart_k_anon_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uvicorn_run: Mock, args: list[str], floor: int,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "pilot-token")
    monkeypatch.setenv("MANTHANA_SERVER_K_ANON", "8")
    result = CliRunner().invoke(cli.app, ["quickstart", *args])
    assert result.exit_code == 0, result.output
    client = TestClient(uvicorn_run.call_args.args[0])
    client.cookies.set("manthana_admin", "pilot-token")
    response = client.get("/ui/api/console/topics", params={"org_id": "pilot"})
    assert response.status_code == 200
    assert response.json()["k_anon_floor"] == floor


def test_doctor_omits_url_secrets_on_success_and_failure(tmp_path: Path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'doctor.db'}?token=confidential-value"
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", url)
    runner = CliRunner()
    for status in (1, 0):
        result = runner.invoke(cli.app, ["doctor"])
        assert "confidential-value" not in result.output
        assert result.exit_code == status
        if status:
            migrate(create_db_engine(url))


@pytest.mark.parametrize("url", [
    "postgresql+psycopg://user:pass@host:sentinel-credential@localhost/db",
    "sqlite://invalid-host/db?password=sentinel-credential",
    "sqlite:///file:pilot?uri=true&vfs=sentinel-credential",
], ids=["malformed-port", "invalid-sqlite-url", "connection-failure"])
def test_default_app_redacts_database_errors(url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", url)
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "pilot-token")
    with pytest.raises(RuntimeError, match="database configuration") as exc:
        build_default_app()
    assert "sentinel-credential" not in "".join(traceback.format_exception(exc.value))


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:"])
def test_memory_store_runs_migrations_on_shared_engine(url: str):
    store = ServerStore.open(url)
    require_head(store.engine)
    store.create_org("pilot", "Pilot")
    assert store.get_org("pilot") is not None


def test_memory_transactions_isolate_commit_from_rollback():
    store = ServerStore.open("sqlite://")
    inserted = Event()
    attempting = Event()
    committed = Event()

    def abort_org():
        with store.transaction() as db:
            store.create_org("aborted", "Aborted", db=db)
            inserted.set()
            assert attempting.wait(timeout=5)
            # Give the competing writer a chance to commit before this rollback.
            committed.wait(timeout=0.25)
            raise RuntimeError("abort")

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(abort_org)
        assert inserted.wait(timeout=5)
        attempting.set()
        with store.transaction() as db:
            store.create_org("committed", "Committed", db=db)
        committed.set()
        with pytest.raises(RuntimeError, match="abort"):
            writer.result(timeout=5)
    assert [org.id for org in store.list_orgs()] == ["committed"]


def test_store_transaction_commits_together_and_rolls_back(head_store: ServerStore):
    store = head_store
    with store.transaction() as db:
        store.create_org("pilot", "Pilot", db=db)
        store.create_team("first", "pilot", "First", db=db)
    with pytest.raises(RuntimeError, match="abort"):
        with store.transaction() as db:
            store.create_team("second", "pilot", "Second", db=db)
            store.upsert_actor("member", "pilot", "second", db=db)
            raise RuntimeError("abort")
    assert [team.id for team in store.list_teams("pilot")] == ["first"]
    assert store.list_actors("pilot") == []


def test_store_transaction_rolls_back_released_savepoint(head_store: ServerStore):
    with pytest.raises(RuntimeError, match="abort"):
        with head_store.transaction() as db:
            with db.begin_nested():
                head_store.create_org("pilot", "Pilot", db=db)
            raise RuntimeError("abort")
    assert head_store.get_org("pilot") is None


@pytest.mark.parametrize("query", ["uri=true", "mode=memory"])
def test_startup_uses_same_sqlite_file_as_migrate(tmp_path: Path, query: str):
    # A plain filename is still a filename with uri=true. Without uri=true
    # SQLite ignores URI-only options such as mode.
    path = tmp_path / "pilot.db"
    url = f"sqlite:///{path}?{query}"
    engine = create_db_engine(url)
    migrate(engine)
    engine.dispose()
    store = ServerStore.open(url)
    store.create_org("pilot", "Pilot")
    assert store.get_org("pilot") is not None
    assert list(tmp_path.iterdir()) == [path]


def test_overlapping_checkouts_open_same_migrated_sqlite_file(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'pilot.db'}"
    engine = create_db_engine(url)
    revision = migrate(engine)
    engine.dispose()

    store = ServerStore.open(url)
    with store.engine.connect() as first, store.engine.connect() as second:
        assert first.connection.driver_connection is not second.connection.driver_connection
        for conn in (first, second):
            result = conn.exec_driver_sql("SELECT version_num FROM alembic_version")
            assert result.scalar_one() == revision
    store.engine.dispose()


def test_serve_validates_database_before_starting_tailscale(tmp_path: Path, monkeypatch):
    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", lambda name: "/test/tailscale")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("started Tailscale"))
    result = CliRunner().invoke(cli.app, ["serve", "--data", str(tmp_path), "--tailscale"])
    assert result.exit_code == 1
    assert "manthana-server migrate" in result.output
