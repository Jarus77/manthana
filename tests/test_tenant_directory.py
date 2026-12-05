"""Mixed-version directory migration. Legacy writers use only frozen SQL.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event

import pytest
from manthana.server.auth import issue_team_token, verify_team_token
from manthana.server.cli import app
from manthana.server.migrations.runner import migrate, require_head
from manthana.server.store import ServerStore
from sqlalchemy import Engine, inspect, text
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
    activate_foundation(store)
    activate_foundation(store)
    assert migrate(legacy_db) == "0002_directory"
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
        conn.exec_driver_sql("DROP TABLE project_team")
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
