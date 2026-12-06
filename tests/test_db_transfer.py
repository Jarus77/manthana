"""Offline SQLite-to-Postgres transfer: every row arrives exactly, or nothing does.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import fcntl
import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import _private_postgres
from manthana.schemas import EngineeringCompaction, Outcome, Surface
from manthana.server import ServerStore, cli, db_transfer
from manthana.server.collaboration import create_thread
from manthana.server.db import create_db_engine, normalize_postgres_url
from manthana.server.db_transfer import TransferError, copy_sqlite_to_postgres
from manthana.server.directory import foundation_phase
from manthana.server.events import append_event, read_events
from manthana.server.jobs import open_queue
from manthana.server.migrations.runner import require_head
from sqlalchemy import Engine, make_url, text
from test_collaboration_access import grant, project, seat
from test_knowledge_store import _note
from typer.testing import CliRunner

_AT = datetime(2026, 3, 4, 5, 6, 7, 891234, tzinfo=UTC)


@pytest.fixture
def db_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """The source: a SQLite file (overrides the two-backend fixture of the same name)."""
    url = f"sqlite:///{tmp_path / 'source.db'}"
    monkeypatch.setenv("MANTHANA_PROJECT_ID_MIGRATION", "deletes-drained")
    engine = create_db_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def pg_url() -> Iterator[str]:
    with _private_postgres() as url:
        yield url.render_as_string(hide_password=False)


def _source(engine: Engine) -> str:
    return engine.url.render_as_string(hide_password=False)


def _tables(url: str) -> set[str]:
    engine = create_db_engine(url)
    try:
        with engine.connect() as conn:
            return set(conn.execute(text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )).scalars())
    finally:
        engine.dispose()


def _fingerprint(engine: Engine) -> str:
    path = Path(str(engine.url.database))
    digest = hashlib.sha256()
    for part in (path, Path(f"{path}-wal")):
        digest.update(part.read_bytes() if part.exists() else b"-")
    return digest.hexdigest()


def _comp(cid: str, intent: str) -> EngineeringCompaction:
    return EngineeringCompaction(
        id=cid, session_id=f"s-{cid}", actor="e@x.com", surface=Surface.claude_code,
        project="ci", started_at=_AT, ended_at=_AT, duration_seconds=61.5,
        task_intent=intent, approach="raised the timeout", outcome=Outcome.success,
        released=True, source="full",
    )


def _populate(store: ServerStore) -> str:
    """Two projects that reuse local IDs, plus every kind of state an install keeps."""
    for org in ("one", "two"):
        project(store, org)
        store.ingest_compaction(_comp("c1", f"修复 flaky CI in {org} — naïve retry 🚀"),
                                org_id=org, team_id="core")
    founder = seat(store, "one", "founder", "founder")
    a = seat(store, "one", "a")
    grant(store, founder, "core", "a")
    with store.transaction() as db:
        thread = create_thread(db, a, "one", "core", title="Déploiement", visibility="shared")
    for i, body in enumerate(["first", "second line\nwith 'quotes' and \"doubles\"", "ünïcødé"]):
        with store.transaction() as db:
            append_event(db, a, "one", "core", thread, request_id=f"r{i}", text=body)
    store.upsert_note(_note("kn-1", org_id="one", body="v1 body"))
    v2 = _note("kn-2", org_id="one", body="v2 body — edited", at=_AT).model_copy(
        update={"version": 2})
    store.supersede_note("kn-1", v2, "one")
    store.add_edges("one", [{"src_type": "note", "src_id": "kn-2", "relation": "cites",
                                "dst_type": "compaction", "dst_id": "c1", "weight": 0.25}])
    store.create_invite("join-core", org_id="one", team_id="core", uses=3,
                        expires_at=_AT + timedelta(days=30))
    store.create_invite("gone", org_id="one", team_id="core", expires_at=_AT)
    store.revoke_invite("gone", org_id="one")
    store.revoke_token("leaked-token", reason="rotated", org_id="one")
    queue = open_queue(store.engine)
    queue.enqueue("one", "mine", "manual", {"window": 90, "note": None, "tags": ["ü", 1.5]})
    store.enqueue_action(action_id="auto_draft_org_skill", org_id="two",
                         payload={"name": "flaky", "evidence": ["c1"], "skill_md": "# Ünï"})
    return thread


def _counts(url: str) -> dict[str, int]:
    engine = create_db_engine(url)
    try:
        with engine.connect() as conn:
            names = conn.execute(text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )).scalars().all() if engine.dialect.name == "postgresql" else conn.execute(text(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )).scalars().all()
            return {n: conn.exec_driver_sql(f'SELECT count(*) FROM "{n}"').scalar_one()
                    for n in names if n != "alembic_version"}
    finally:
        engine.dispose()


def test_head_source_arrives_exactly_and_stays_untouched(db_engine, head_store, pg_url) -> None:
    with db_engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    thread = _populate(head_store)
    wal = Path(f"{db_engine.url.database}-wal")
    assert wal.exists() and wal.stat().st_size > 0  # recent writes not yet checkpointed
    before, expected = _fingerprint(db_engine), _counts(_source(db_engine))

    copied = copy_sqlite_to_postgres(_source(db_engine), pg_url)

    assert _fingerprint(db_engine) == before
    assert copied == expected and copied["thread_events"] == 3 and copied["invite"] == 1
    assert _counts(pg_url) == expected
    target = create_db_engine(pg_url)
    try:
        require_head(target)
        store = ServerStore(target)
        with store.transaction() as db:
            assert foundation_phase(db) == "active"
            events = read_events(db, seat(store, "one", "a"), "one", "core", thread)
            created = db.execute(text(
                "SELECT started_at FROM released_compaction WHERE id='one::c1'")).scalar_one()
            job = db.execute(text("SELECT payload::text, result FROM jobs")).one()
        assert [e.text for e in events] == ["first", "second line\nwith 'quotes' and \"doubles\"",
                                            "ünïcødé"]
        assert [e.seq for e in events] == [1, 2, 3]
        with head_store.transaction() as db:
            assert created == db.execute(text(
                "SELECT started_at FROM released_compaction WHERE id='one::c1'")).scalar_one()
        assert '"tags"' in job[0] and job[1] is None
        assert [n.id for n in store.note_history("kn-2", "one")] == ["kn-2", "kn-1"]
        assert store.get_note("kn-2", "one").body == "v2 body — edited"  # type: ignore[union-attr]
        assert store.get_invite("gone") is None and store.get_invite("join-core") is not None
        assert store.is_token_revoked("leaked-token")
        two = store.get_compaction("c1", "two")
        assert two is not None and "in two" in two.task_intent
        # Triggers are back on: a new project registers its permanent ID.
        store.create_org("three", "Three")
        with store.transaction() as db:
            assert db.execute(text(
                "SELECT live_id FROM project_id_registry WHERE id='three'")).scalar_one() == "three"
            ledger = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        assert len(ledger) == 1
    finally:
        target.dispose()


def test_unversioned_source_is_adopted_and_activated(
    db_engine, legacy_db, pg_url, monkeypatch
) -> None:
    monkeypatch.delenv("MANTHANA_PROJECT_ID_MIGRATION", raising=False)
    before = _fingerprint(legacy_db)
    copied = copy_sqlite_to_postgres(_source(legacy_db), pg_url)
    assert _fingerprint(legacy_db) == before
    assert copied["org"] == 1 and copied["released_compaction"] == 1 and copied["invite"] == 1
    target = create_db_engine(pg_url)
    try:
        require_head(target)
        with target.connect() as conn:
            assert conn.execute(text("SELECT phase FROM foundation_state")).scalar_one() == "active"
            assert conn.execute(text("SELECT origin FROM foundation_bootstrap")).scalar_one() \
                == "adopted"
            assert conn.execute(text("SELECT count(*) FROM directory_journal")).scalar_one() == 0
    finally:
        target.dispose()


def test_late_failure_leaves_destination_empty_and_retry_works(
    db_engine, head_store, pg_url, monkeypatch
) -> None:
    _populate(head_store)

    def boom(*_a, **_kw):
        raise RuntimeError("disk full at postgresql://user:hunter2@db/x")

    monkeypatch.setattr(db_transfer, "_verify", boom)
    with pytest.raises(TransferError) as exc:
        copy_sqlite_to_postgres(_source(db_engine), pg_url)
    assert "hunter2" not in str(exc.value)
    assert _tables(pg_url) == set()
    monkeypatch.undo()
    assert copy_sqlite_to_postgres(_source(db_engine), pg_url)["thread_events"] == 3


def test_binary_in_a_text_column_is_refused_without_a_partial_copy(
    db_engine, head_store, pg_url
) -> None:
    project(head_store)
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE org SET name=:b WHERE id='one'"), {"b": b"\x00\xff"})
    with pytest.raises(TransferError, match="org.name"):
        copy_sqlite_to_postgres(_source(db_engine), pg_url)
    assert _tables(pg_url) == set()
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE org SET name=:b WHERE id='one'"), {"b": "nul\x00here"})
    with pytest.raises(TransferError, match="Copying org"):
        copy_sqlite_to_postgres(_source(db_engine), pg_url)
    assert _tables(pg_url) == set()


def test_refusals_happen_before_anything_changes(db_engine, head_store, pg_url, tmp_path) -> None:
    project(head_store)
    source = _source(db_engine)
    before = _fingerprint(db_engine)
    missing = tmp_path / "nope.db"
    for bad_source in (f"sqlite:///{missing}", "sqlite://", pg_url):
        with pytest.raises(TransferError):
            copy_sqlite_to_postgres(bad_source, pg_url)
    assert not missing.exists()
    for bad_target in ("mysql://u@localhost/x", "postgresql+asyncpg://u@localhost/x",
                       f"sqlite:///{tmp_path / 'other.db'}"):
        with pytest.raises(TransferError, match="PostgreSQL"):
            copy_sqlite_to_postgres(source, bad_target)
    assert not (tmp_path / "other.db").exists()

    lock_path = Path(f"{Path(str(db_engine.url.database)).resolve()}.worker.lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TransferError, match="worker"):
            copy_sqlite_to_postgres(source, pg_url)

    queue = open_queue(head_store.engine)
    queue.enqueue("one", "mine", "manual", {})
    assert queue.claim("w") is not None
    with pytest.raises(TransferError, match="lease"):
        copy_sqlite_to_postgres(source, pg_url)
    assert _tables(pg_url) == set()
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET available_at=0"))  # the lease lapsed
    before = _fingerprint(db_engine)

    target = create_db_engine(pg_url)
    try:
        with target.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE stray (id int)")
        with pytest.raises(TransferError, match="empty"):
            copy_sqlite_to_postgres(source, pg_url)
        assert _tables(pg_url) == {"stray"}
        with target.begin() as conn:
            conn.exec_driver_sql("DROP TABLE stray")
    finally:
        target.dispose()
    copy_sqlite_to_postgres(source, pg_url)
    with pytest.raises(TransferError, match="empty"):
        copy_sqlite_to_postgres(source, pg_url)  # a second run never merges
    assert _fingerprint(db_engine) == before


def test_connection_errors_never_echo_the_url(tmp_path) -> None:
    source = tmp_path / "s.db"
    sqlite3.connect(source).close()
    with pytest.raises(TransferError) as exc:
        copy_sqlite_to_postgres(f"sqlite:///{source}",
                                "postgresql://u:supersecret@127.0.0.1:1/x?connect_timeout=2")
    assert "supersecret" not in str(exc.value) and "127.0.0.1" not in str(exc.value)


def test_bare_postgres_urls_use_psycopg() -> None:
    for raw in ("postgresql://u@h/db", "postgres://u@h/db", "postgresql+psycopg://u@h/db"):
        assert normalize_postgres_url(raw).drivername == "postgresql+psycopg"
    for raw in ("postgresql+psycopg2://u@h/db", "mysql://u@h/db", "sqlite:///x"):
        with pytest.raises(ValueError):
            normalize_postgres_url(raw)


def test_cli_reads_the_destination_from_the_environment(
    db_engine, head_store, pg_url, monkeypatch
) -> None:
    project(head_store)
    runner = CliRunner()
    monkeypatch.setenv("DEST_URL", pg_url)
    for args in ([], ["--to-env", "DEST_URL", "--to", pg_url], ["--to-env", "MISSING_VAR"],
                 ["--to", "postgresql://u:pw@localhost/x"]):
        result = runner.invoke(cli.app, ["migrate-db", "--from", _source(db_engine), *args])
        assert result.exit_code != 0
        assert "pw@" not in result.output
    assert _tables(pg_url) == set()
    result = runner.invoke(cli.app, ["migrate-db", "--from", _source(db_engine),
                                     "--to-env", "DEST_URL"])
    assert result.exit_code == 0, result.output
    password = make_url(pg_url).password
    assert pg_url not in result.output and (not password or password not in result.output)
    assert "Copied" in result.output and _counts(pg_url)["org"] == 1
