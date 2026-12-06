"""Mixed-version directory migration. Legacy writers use only frozen SQL.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from manthana.server.auth import issue_team_token, verify_team_token
from manthana.server.cli import app
from manthana.server.migrations.runner import migrate, require_head
from manthana.server.store import ServerStore
from sqlalchemy import Engine, event, inspect, text
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner


def teams(store, org):
    return {r.id: r.name for r in store.list_teams(org)}


def actors(store, org):
    return {r.id: (r.team_id, r.display_name) for r in store.list_actors(org)}


def test_empty_install_scopes_directory_upserts(head_store: ServerStore):
    from manthana.server.directory import foundation_phase, reconcile_directory

    with head_store.transaction() as db:
        assert foundation_phase(db) == "active"
    for name in ("project_team", "project_actor"):
        assert inspect(head_store.engine).get_pk_constraint(name)["constrained_columns"] == [
            "org_id",
            "id",
        ]
    for org in ("one", "two", "one"):
        head_store.create_org(org, org)
        head_store.create_team("core", org, org.title())
        head_store.upsert_actor("sam", org, "core", org.title())
    head_store.upsert_actor("other", "one", "implicit")
    with head_store.transaction() as db:
        reconcile_directory(db)
    assert teams(head_store, "one") == {"core": "One", "implicit": "implicit"}
    assert teams(head_store, "two") == {"core": "Two"}
    assert actors(head_store, "two") == {"sam": ("core", "Two")}
    assert actors(head_store, "one")["sam"] == ("core", "One")


def test_activation_reconciles_surviving_evidence(legacy_db: Engine):
    secret = "x" * 40
    token = issue_team_token(secret, org_id="legacy-org", team_id="core", actor="sam")
    with legacy_db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO org VALUES ('two', 'Two', 'now')")
        conn.exec_driver_sql("UPDATE released_compaction SET team_id='core', actor='sam'")
        conn.exec_driver_sql("UPDATE invite SET team_id='invite-only'")
        conn.exec_driver_sql("INSERT INTO actor VALUES ('orphan', '', 'lost', NULL)")
        conn.exec_driver_sql(
            "INSERT INTO raw_transcript VALUES ('raw', 'legacy-digest', 'legacy-org', "
            "'unchanged/key', 'now')"
        )
        conn.exec_driver_sql("INSERT INTO team VALUES ('core', 'two', 'Original Two')")
        conn.exec_driver_sql("INSERT INTO actor VALUES ('sam', 'two', 'core', 'Original Sam')")
    assert migrate(legacy_db, "0001_v079") == "0001_v079"
    assert migrate(legacy_db, "0002_directory") == "0002_directory"
    migrate(legacy_db)
    require_head(legacy_db)
    from manthana.server.directory import activate_foundation, foundation_phase

    store = ServerStore(legacy_db)
    with store.transaction() as db:
        assert foundation_phase(db) == "legacy"
        # The original owner's capture proves the overwritten actor/team, but
        # cannot supply the other project's display name.
        assert db.execute(
            text(
                "SELECT team_id, display_name FROM project_actor "
                "WHERE org_id='legacy-org' AND id='sam'"
            )
        ).one() == ("core", None)
    assert "core" not in teams(store, "legacy-org")
    # Mixed candidate/old writes still use v0.7.9 last-writer-wins semantics.
    store.create_team("core", "legacy-org", "New Core")
    assert "core" not in teams(store, "two")
    with legacy_db.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE actor SET org_id='legacy-org', display_name='New Sam' WHERE id='sam'"
        )
        conn.exec_driver_sql("INSERT INTO team VALUES ('late', 'two', 'Late')")
        conn.exec_driver_sql("UPDATE team SET org_id='legacy-org', name='Moved' WHERE id='late'")
        conn.exec_driver_sql("DELETE FROM team WHERE id='late'")
        conn.exec_driver_sql("DELETE FROM actor WHERE id='engineer@example.org'")
        # A genuine deletion wins even when the old invite still mentions the tuple.
        conn.exec_driver_sql("INSERT INTO team VALUES ('gone', 'two', 'Temporary')")
        conn.exec_driver_sql(
            "INSERT INTO invite SELECT 'second', 'two', 'gone', NULL, "
            "1, expires_at, created_at, NULL FROM invite WHERE code='legacy-invite'"
        )
        conn.exec_driver_sql("DELETE FROM team WHERE id='gone'")
        conn.exec_driver_sql("INSERT INTO actor VALUES ('visitor','two','gone',NULL)")
        conn.exec_driver_sql("DELETE FROM actor WHERE id='visitor'")
    activate_foundation(store)
    activate_foundation(store)
    config = Config(str(Path(__file__).resolve().parents[1] / "server" / "alembic.ini"))
    assert migrate(legacy_db) == ScriptDirectory.from_config(config).get_current_head()
    assert teams(store, "two") == {"core": "Original Two", "late": "Late"}
    assert teams(store, "legacy-org") == {
        "core": "New Core",
        "legacy-team": "Engineering",
        "invite-only": "invite-only",
    }
    assert actors(store, "two") == {"sam": ("core", "Original Sam")}
    assert actors(store, "legacy-org") == {"sam": ("core", "New Sam")}
    assert store.raw_object_keys("legacy-org") == ["unchanged/key"]
    claims = verify_team_token(secret, token)
    digest = store.get_owned_compaction("legacy-digest", claims.org_id, claims.team_id)
    assert digest is not None and digest.task_intent == "Check the migration fixture"
    invite = store.get_invite("legacy-invite")
    assert invite is not None and invite.uses_left == 1
    with store.transaction() as db:
        assert foundation_phase(db) == "active"
        assert db.execute(text("SELECT id, role FROM identity")).all() == [
            ("google:legacy-founder", "founder")
        ]
        assert db.execute(text("SELECT id FROM actor WHERE org_id=''")).scalar_one() == "orphan"
        assert db.execute(text("SELECT orphan_count FROM foundation_state")).scalar_one() == 1
        assert (
            db.execute(text("SELECT count(*) FROM project_actor WHERE id='orphan'")).scalar() == 0
        )


def test_activation_failure_rolls_back_and_can_retry(legacy_db, monkeypatch):
    from manthana.server import directory

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with legacy_db.begin() as conn:
        conn.exec_driver_sql("UPDATE team SET name='Final'")
    reconcile = directory.reconcile_directory

    def fail(db):
        reconcile(db)
        raise RuntimeError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(directory, "reconcile_directory", fail)
        with pytest.raises(RuntimeError, match="injected"):
            directory.activate_foundation(store)
    with store.transaction() as db:
        assert directory.foundation_phase(db) == "legacy"
        assert db.execute(text("SELECT name FROM project_team")).scalar_one() == "Engineering"
    directory.activate_foundation(store)
    assert teams(store, "legacy-org") == {"legacy-team": "Final"}


def test_cli_reports_phase_and_requires_head(legacy_db, tmp_path: Path):
    runner = CliRunner()
    args = ["--data", str(tmp_path)]
    migrate(legacy_db, "0001_v079")
    assert runner.invoke(app, ["activate-foundation", *args]).exit_code == 1
    migrate(legacy_db)
    status = runner.invoke(app, ["foundation-status", *args])
    assert status.exit_code == 0 and "legacy" in status.output
    for _ in range(2):
        result = runner.invoke(app, ["activate-foundation", *args])
        assert result.exit_code == 0 and "active" in result.output
    assert "active" in runner.invoke(app, ["foundation-status", *args]).output


def test_activation_waits_for_open_writer(legacy_db: Engine):
    from manthana.server.directory import activate_foundation

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    started = Event()

    def activate():
        started.set()
        activate_foundation(store)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with legacy_db.begin() as writer:
            writer.exec_driver_sql("UPDATE team SET name='Concurrent'")
            future = pool.submit(activate)
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.2)
        future.result(timeout=10)
    assert teams(store, "legacy-org") == {"legacy-team": "Concurrent"}


def test_upgrade_backfills_only_persistent_schema(legacy_db):
    from manthana.server.migrations.runner import upgrade_connection

    migrate(legacy_db, "0001_v079")
    with legacy_db.begin() as db:
        db.exec_driver_sql("CREATE TEMP TABLE actor (unrelated INTEGER)")
        db.exec_driver_sql("CREATE TEMP TABLE project_team (marker INTEGER)")
        db.exec_driver_sql("INSERT INTO project_team VALUES (42)")
        upgrade_connection(db, "0002_directory")
        assert db.exec_driver_sql("SELECT marker FROM project_team").scalar_one() == 42
    legacy_db.dispose()
    with legacy_db.connect() as db:
        assert db.exec_driver_sql("SELECT name FROM project_team").scalar_one() == "Engineering"


def test_status_reads_sqlite_while_writer_is_open(tmp_path, monkeypatch):
    from manthana.server.db import create_db_engine

    path = tmp_path / "status.sqlite"
    engine = create_db_engine(f"sqlite:///{path}")
    try:
        migrate(engine)
        monkeypatch.setenv(
            "MANTHANA_SERVER_DB_URL", f"sqlite:///file:{path}?mode=rw&uri=true&timeout=0.1"
        )
        with engine.begin() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            result = CliRunner().invoke(app, ["foundation-status", "--data", str(tmp_path)])
            assert result.exit_code == 0 and "active" in result.output
        assert not (tmp_path / "server-secrets.toml").exists()
    finally:
        engine.dispose()


def test_head_rejects_incomplete_directory(head_store):
    from manthana.server.migrations.runner import SchemaMismatch

    with head_store.engine.begin() as conn:
        for table in ("event_sources", "thread_events", "threads", "room_memberships",
                      "project_team"):  # rooms and threads depend on teams
            conn.exec_driver_sql(f"DROP TABLE {table}")
    with pytest.raises(SchemaMismatch):
        require_head(head_store.engine)


def test_directory_reads_share_pending_writes_and_rollback(head_store):
    head_store.create_org("one", "One")
    with pytest.raises(RuntimeError, match="abort"):
        with head_store.transaction() as db:
            head_store.create_team("core", "one", "Before", db=db)
            head_store.upsert_actor("sam", "one", "core", "Before", db=db)
            team = head_store.list_teams("one", db=db)[0]
            actor = head_store.list_actors("one", db=db)[0]
            assert (team.name, actor.display_name) == ("Before", "Before")
            head_store.create_team("core", "one", "After", db=db)
            head_store.upsert_actor("sam", "one", "core", "After", db=db)
            assert head_store.list_teams("one", db=db)[0].name == "After"
            assert head_store.list_actors("one", db=db)[0].display_name == "After"
            raise RuntimeError("abort")
    assert teams(head_store, "one") == actors(head_store, "one") == {}


def test_onboarding_keeps_registered_team_across_activation(legacy_db):
    from auth_helpers import named_founder_token
    from fastapi.testclient import TestClient
    from manthana.server import ServerConfig, create_app
    from manthana.server.auth import PendingSignup
    from manthana.server.directory import activate_foundation
    from manthana.server.llm import MockProvider
    from manthana.server.signup import join_domain_org, live_invite
    from manthana.server.storage import InMemoryObjectStore
    from manthana.server.ui import COOKIE

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    store.create_org("acme", "Acme")
    store.create_team("acme-core", "acme", "Core")
    store.upsert_actor("sam", "acme", "aaa")
    activate_foundation(store)
    store.create_team("another-room", "acme", "Another room")
    assert "aaa" in teams(store, "acme")

    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    client = TestClient(create_app(config, store, InMemoryObjectStore(), MockProvider("{}")))
    welcome_code = live_invite(store, "acme")
    client.cookies.set(COOKIE, named_founder_token(store, config.jwt_secret, "acme"))
    console = client.post("/ui/api/console/invites", json={})
    assert console.status_code == 200
    for code in (welcome_code, console.json()["code"]):
        response = client.post("/v1/enroll", json={"code": code, "actor": "new"})
        assert response.status_code == 200
        claims = verify_team_token(config.jwt_secret, response.json()["token"])
        assert (claims.org_id, claims.team_id) == ("acme", "acme-core")

    store.claim_domain("acme.example", "acme", verified=True)
    pending = PendingSignup("google:new", "new@acme.example", hosted_domain="acme.example")
    assert join_domain_org(store, pending, "acme") == "acme"
    assert actors(store, "acme")[pending.email][0] == "acme-core"


def test_activation_retains_actor_label_only_until_deletion(legacy_db):
    from manthana.server.directory import activate_foundation

    with legacy_db.begin() as conn:
        for actor in ("sam", "recreated"):
            conn.execute(
                text("INSERT INTO actor VALUES (:actor,'legacy-org','old','Sam')"),
                {"actor": actor},
            )
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    store.upsert_actor("sam", "legacy-org", "current")
    store.upsert_actor("sam", "legacy-org", "latest")
    store.upsert_actor("recreated", "legacy-org", "old")
    with legacy_db.begin() as conn:
        conn.exec_driver_sql("DELETE FROM actor WHERE id='recreated'")
        conn.exec_driver_sql("INSERT INTO actor VALUES ('recreated','legacy-org','new',NULL)")
    activate_foundation(store)
    assert teams(store, "legacy-org") == {
        "legacy-team": "Engineering", "old": "old", "current": "current",
        "latest": "latest", "new": "new",
    }
    assert actors(store, "legacy-org")["sam"] == ("latest", "Sam")
    assert actors(store, "legacy-org")["recreated"] == ("new", None)


def test_activation_between_org_and_team_writes(legacy_db):
    from time import monotonic, sleep

    from manthana.server.directory import activate_foundation

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL phase and table lock ordering")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.transaction() as writer:
            store.create_org("concurrent", "Concurrent", db=writer)
            pid = writer.execute(text("SELECT pg_backend_pid()")).scalar_one()
            activation = pool.submit(activate_foundation, store)
            waiting = text(
                "SELECT EXISTS (SELECT FROM pg_stat_activity "
                "WHERE :writer = ANY(pg_blocking_pids(pid)))"
            )
            with legacy_db.connect().execution_options(isolation_level="AUTOCOMMIT") as monitor:
                deadline = monotonic() + 3
                while not monitor.execute(waiting, {"writer": pid}).scalar_one():
                    assert monotonic() < deadline, "activation never waited for this writer"
                    sleep(0.02)
            store.create_team("late", "concurrent", "Late", db=writer)
        activation.result(timeout=10)
    assert teams(store, "concurrent") == {"late": "Late"}


@contextmanager
def slow_actor_backfill(engine):
    started = Event()

    def slow_backfill(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("INSERT INTO") and ".project_actor " in statement:
            statement += " AND (SELECT TRUE FROM pg_sleep(7))"
            started.set()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", slow_backfill, retval=True)
    try:
        yield started
    finally:
        event.remove(engine, "before_cursor_execute", slow_backfill)


def test_slow_backfill_aborts_and_releases_legacy_writer_locks(legacy_db):
    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL migration statement timeout")
    migrate(legacy_db, "0001_v079")
    with slow_actor_backfill(legacy_db):
        with pytest.raises(OperationalError, match="statement timeout"):
            migrate(legacy_db, "0002_directory")
    with legacy_db.begin() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
            "0001_v079"
        )
        assert "project_team" not in inspect(db).get_table_names()
        db.exec_driver_sql("LOCK TABLE team, actor IN ROW EXCLUSIVE MODE NOWAIT")
    migrate(legacy_db, "0002_directory")


def test_slow_activation_releases_waiting_writer_and_can_retry(legacy_db):
    from manthana.server.directory import PHASE_LOCK, activate_foundation, foundation_phase

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL activation statement timeout")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with slow_actor_backfill(legacy_db) as started, ThreadPoolExecutor(max_workers=1) as pool:
        activation = pool.submit(activate_foundation, store)
        assert started.wait(5)
        with store.transaction() as writer:
            writer.execute(text("SET LOCAL lock_timeout = '10s'"))
            assert not writer.execute(
                text("SELECT pg_try_advisory_xact_lock_shared(:key)"), {"key": PHASE_LOCK}
            ).scalar_one()
            store.create_team("legacy-team", "legacy-org", "After timeout", db=writer)
        with pytest.raises(OperationalError, match="statement timeout"):
            activation.result(timeout=10)
    with store.transaction() as db:
        assert foundation_phase(db) == "legacy"
        assert db.execute(text("SELECT name FROM team")).scalar_one() == "After timeout"
        assert db.execute(text("SELECT name FROM project_team")).scalar_one() == "Engineering"
    activate_foundation(store)
    with store.transaction() as db:
        assert foundation_phase(db) == "active"
    assert teams(store, "legacy-org") == {"legacy-team": "After timeout"}


def test_upgrade_restores_caller_timeouts(legacy_db):
    from manthana.server.migrations.runner import upgrade_connection

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL transaction-local timeouts")
    migrate(legacy_db, "0001_v079")
    with legacy_db.begin() as db:
        db.exec_driver_sql("SET LOCAL lock_timeout = '17s'")
        db.exec_driver_sql("SET LOCAL statement_timeout = '23s'")
        upgrade_connection(db, "0002_directory")
        assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "17s"
        assert db.exec_driver_sql("SHOW statement_timeout").scalar_one() == "23s"
