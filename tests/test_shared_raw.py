"""Raw transcripts shared by the API and worker. SPDX-License-Identifier: AGPL-3.0-or-later"""

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from manthana.server.cli import _resolve_config
from manthana.server.config import ServerConfig
from manthana.server.storage import FileObjectStore, make_object_store


@pytest.fixture(autouse=True)
def isolate_server_env(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(os.environ):
        if name.startswith("MANTHANA_SERVER_"):
            monkeypatch.delenv(name)


def test_native_pilot_reopens_raw_objects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_ENRICHMENT", "1")
    config = _resolve_config(str(tmp_path))
    key = "acme/team/session.json"
    assert make_object_store(config).put(key, b"released") == key

    restarted = _resolve_config(str(tmp_path))
    worker = make_object_store(restarted)
    assert worker.get(key) == b"released"
    assert Path(restarted.raw_dir) == tmp_path / "raw"
    assert restarted.enable_enrichment
    assert restarted.jwt_secret == config.jwt_secret
    assert restarted.admin_token == config.admin_token
    assert "MANTHANA_SERVER_JWT_SECRET" not in os.environ
    assert "MANTHANA_SERVER_ADMIN_TOKEN" not in os.environ
    assert worker.delete(key)
    assert make_object_store(config).get(key) is None
    assert worker.delete(key)


@pytest.mark.parametrize("env_secrets", [False, True], ids=["pilot", "compose"])
def test_explicit_shared_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_secrets: bool,
):
    if env_secrets:
        monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
        monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")
    root = tmp_path / "volume"
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    monkeypatch.setenv("MANTHANA_SERVER_RAW_DIR", str(root))
    pilot = tmp_path / "pilot"
    store = make_object_store(_resolve_config(str(pilot)))
    keys = ["org-a/session.json", "org-b/session.json", "../escape", "π/%2F\x00"]
    for key in keys:
        assert store.put(key, key.encode()) == key
    config = ServerConfig.from_env() if env_secrets else _resolve_config(str(pilot))
    reader = make_object_store(config)
    assert [reader.get(key) for key in keys] == [key.encode() for key in keys]
    lock = root / ".manthana-upload.lock"
    files = [path for path in root.rglob("*") if path.is_file() and path != lock]
    assert not lock.exists() or lock.read_bytes() == b""
    assert len(files) == len(keys)
    assert all(re.fullmatch(r"[0-9a-f]{64}", path.name) for path in files)
    assert all(stat.S_IMODE(path.stat().st_mode) & 0o077 == 0 for path in files)
    assert not (tmp_path / "escape").exists()


def test_failed_replacement_preserves_previous_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    store = make_object_store(_resolve_config(str(tmp_path)))
    key = "session"
    store.put(key, b"complete")
    files_before = set(tmp_path.rglob("*"))

    def interrupt(src, dst):
        assert Path(src).parent == Path(dst).parent
        assert stat.S_IMODE(Path(src).stat().st_mode) & 0o077 == 0
        assert store.get(key) == b"complete"
        raise OSError("replacement interrupted")

    monkeypatch.setattr(os, "replace", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        store.put(key, b"replacement")
    assert store.get(key) == b"complete"
    assert set(tmp_path.rglob("*")) == files_before


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file size limit")
def test_partial_disk_write_never_publishes_truncated_bytes(tmp_path: Path):
    store = make_object_store(_resolve_config(str(tmp_path)))
    store.put("session", b"complete")
    files_before = set(tmp_path.rglob("*"))
    # Limit the child alone. A real short write followed by EFBIG exercises
    # cleanup even when flushing buffered bytes at close is what fails.
    child = """
import errno, resource, signal, sys
from manthana.server.cli import _resolve_config
from manthana.server.storage import make_object_store
store = make_object_store(_resolve_config(sys.argv[1]))
assert store.get("session") == b"complete"
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))
try:
    store.put("session", b"x" * 32768)
except OSError as exc:
    if exc.errno != errno.EFBIG:
        raise
else:
    sys.exit("expected a short disk write")
"""
    subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=20, check=True)
    assert store.get("session") == b"complete"
    assert set(tmp_path.rglob("*")) == files_before


@pytest.mark.parametrize("restart", [True, False], ids=["restarted", "already-running"])
def test_purge_after_writer_dies_before_replace(tmp_path: Path, restart: bool):
    from manthana.server import ServerStore
    from manthana.server.purge import delete_org

    config = _resolve_config(str(tmp_path))
    objects = make_object_store(config)
    key = "acme/team/session"
    objects.put(key, b"original transcript")
    db = ServerStore.open("sqlite://")
    db.create_org("acme", "Acme")
    db.record_raw("session", "acme", key)
    child = """
import os, sys
from pathlib import Path
from manthana.server.cli import _resolve_config
from manthana.server.storage import make_object_store

def die_before_replace(src, dst):
    assert Path(src).read_bytes() == b"replacement transcript"
    os._exit(23)

objects = make_object_store(_resolve_config(sys.argv[1]))
os.replace = die_before_replace
objects.put(sys.argv[2], b"replacement transcript")
"""
    result = subprocess.run([sys.executable, "-c", child, str(tmp_path), key], timeout=20)
    assert result.returncode == 23
    if restart:
        objects = make_object_store(config)
        assert b"replacement transcript" not in [
            p.read_bytes() for p in Path(config.raw_dir).iterdir()
        ]
    assert objects.get(key) == b"original transcript"
    report = delete_org(db, objects, org_id="acme", confirm=True)
    assert report.error is None and report.blobs_deleted == 1
    assert objects.get(key) is None
    assert all(b"transcript" not in p.read_bytes() for p in Path(config.raw_dir).rglob("*")
               if p.is_file())


def test_restart_preserves_in_flight_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    config = _resolve_config(str(tmp_path))
    writer = make_object_store(config)
    ready, resume = Event(), Event()
    replace = os.replace

    def pause_before_replace(src, dst):
        ready.set()
        assert resume.wait(timeout=10)
        replace(src, dst)

    with ThreadPoolExecutor() as pool:
        monkeypatch.setattr(os, "replace", pause_before_replace)
        upload = pool.submit(writer.put, "key", b"complete")
        try:
            assert ready.wait(timeout=10)
            restarted = make_object_store(config)
        finally:
            resume.set()
        upload.result(timeout=10)
    assert restarted.get("key") == b"complete"


@pytest.fixture
def raw_session(head_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from datetime import UTC, datetime

    from manthana.schemas import EngineeringCompaction, Outcome, Surface

    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    config = _resolve_config(str(tmp_path))
    head_store.create_org("acme", "Acme")
    now = datetime.now(UTC)
    head_store.ingest_compaction(EngineeringCompaction(
        id="session", session_id="session", actor="me", project="demo", surface=Surface.codex,
        started_at=now, ended_at=now, duration_seconds=0, task_intent="test", approach="test",
        released=True, outcome=Outcome.success,
    ), org_id="acme", team_id="team")
    return config, head_store


def test_first_upload_crash_after_replace_is_purgeable(raw_session, tmp_path: Path):
    from manthana.server import ServerStore
    from manthana.server.purge import delete_org

    config, writer = raw_session
    writer.record_enrichment_attempt("acme", "session", state="waiting", count_attempt=False)
    child = """
import os, sys
from fastapi.testclient import TestClient
from manthana.server import ServerStore, create_app
from manthana.server.auth import issue_team_token
from manthana.server.cli import _resolve_config
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import make_object_store

config = _resolve_config(sys.argv[1])
store = ServerStore.open(config.db_url)
client = TestClient(create_app(config, store, make_object_store(config), ScriptedProvider([])))
record_raw = store.record_raw
def die_before_commit(*args, **kwargs):
    record_raw(*args, **kwargs)
    os._exit(23)
store.record_raw = die_before_commit
token = issue_team_token(config.jwt_secret, org_id="acme", team_id="team", actor="me")
client.post("/v1/compactions/session/raw", json={"content": '{"transcript":1}'},
            headers={"Authorization": "Bearer " + token})
"""
    result = subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=20)
    assert result.returncode == 23
    store = ServerStore.open(config.db_url)
    objects = make_object_store(config)
    key = "acme/team/session.jsonl"
    try:
        assert store.get_raw_key("session", "acme") is None
        state = store.get_enrichment_state("acme", "session")
        assert state is not None and state.state == "waiting"
        assert objects.get(key) == b'{"transcript":1}'
        report = delete_org(store, objects, org_id="acme", confirm=True)
        assert report.error is None and report.blobs_deleted == 1
        assert objects.get(key) is None and store.raw_object_keys("acme") == []
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("purge_first", [True, False], ids=["intent-committed", "publishing"])
@pytest.mark.parametrize("whole_org", [True, False], ids=["tenant", "compaction"])
def test_purge_racing_first_upload(raw_session, monkeypatch, purge_first, whole_org):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from contextlib import contextmanager
    from threading import Event

    from manthana.server import ServerStore
    from manthana.server.purge import PurgeSelector, delete_org, purge

    config, writer = raw_session
    objects = make_object_store(config)
    eraser = ServerStore(writer.engine)
    ready, resume, deleting = Event(), Event(), Event()
    key = "acme/team/session.jsonl"

    def pause():
        ready.set()
        assert resume.wait(timeout=10)

    if purge_first:
        scope = writer.raw_scope

        @contextmanager
        def pause_after_reservation(org_id):
            with scope(org_id) as bind:
                yield bind
            if not ready.is_set():
                pause()

        monkeypatch.setattr(writer, "raw_scope", pause_after_reservation)
    else:
        put = objects.put

        def paused_put(key, data):
            pause()
            return put(key, data)

        monkeypatch.setattr(objects, "put", paused_put)

    original = eraser.get_compaction("session", "acme")
    assert original is not None

    def erase():
        deleting.set()
        if whole_org:
            return delete_org(eraser, objects, org_id="acme", confirm=True)
        return purge(eraser, objects, org_id="acme", selector=PurgeSelector(contains="test"),
                     confirm=True)

    with ThreadPoolExecutor(2) as pool:
        upload = pool.submit(writer.publish_raw, "session", "acme", "team", key, b"raw", objects)
        try:
            assert ready.wait(timeout=10)
            deletion = pool.submit(erase)
            assert deleting.wait(timeout=10)
            if purge_first:
                assert deletion.result(timeout=10).error is None
                if not whole_org:
                    # Even a new digest with the same ID cannot revive the old intent.
                    eraser.ingest_compaction(original, org_id="acme", team_id="team")
            else:
                with pytest.raises(TimeoutError):
                    deletion.result(timeout=0.2)
        finally:
            resume.set()
        assert upload.result(timeout=10) == (None if purge_first else key)
        assert deletion.result(timeout=10).error is None
    assert objects.get(key) is None
    assert eraser.raw_object_keys("acme") == []


@pytest.mark.parametrize("env_secrets", [False, True], ids=["pilot", "compose"])
def test_relative_raw_directory_is_rejected_from_either_cwd(tmp_path, monkeypatch, env_secrets):
    if env_secrets:
        monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
        monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    monkeypatch.setenv("MANTHANA_SERVER_RAW_DIR", "volume")
    for process in ("api", "worker"):
        cwd = tmp_path / process
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        with pytest.raises(ValueError, match="MANTHANA_SERVER_RAW_DIR must be an absolute path"):
            _resolve_config(str(tmp_path / "pilot"))
        assert not (cwd / "volume").exists()


def test_concurrent_first_start_publishes_one_private_credentials_file(tmp_path, monkeypatch):
    import secrets
    import tomllib
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    # Stop both callers after both observed an empty data directory.
    # Check permissions on the inode itself before it acquires its public name.
    barrier = Barrier(2)
    generate = secrets.token_hex
    open_file = os.open
    creation_modes = []

    def open_private(path, flags, mode=0o777, **kwargs):
        fd = open_file(path, flags, mode, **kwargs)
        if flags & os.O_CREAT and Path(path).parent == tmp_path:
            creation_modes.append(mode)
        return fd

    def token_hex(nbytes):
        if nbytes == 32:
            barrier.wait(timeout=5)
        return generate(nbytes)

    monkeypatch.setattr(secrets, "token_hex", token_hex)
    monkeypatch.setattr(os, "open", open_private)
    with ThreadPoolExecutor(2) as pool:
        configs = list(pool.map(_resolve_config, [str(tmp_path)] * 2))
    path = tmp_path / "server-secrets.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert creation_modes == [0o600, 0o600]
    assert list(tmp_path.iterdir()) == [path]
    winner = tomllib.loads(path.read_text())["secrets"]
    assert all(config.jwt_secret == winner["jwt_secret"] and
               config.admin_token == winner["admin_token"] for config in configs)


@pytest.mark.parametrize("interrupted", [False, True], ids=["changed-team", "interrupted-first"])
def test_v079_purge_erases_candidate_upload_bytes(legacy_db, tmp_path, monkeypatch, interrupted):
    from manthana.server import ServerStore
    from manthana.server.migrations.runner import migrate
    from sqlalchemy import text

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    objects = FileObjectStore(tmp_path / "raw")
    org, cid, team = "legacy-org", "legacy-digest", "legacy-team"
    first_key = f"{org}/{team}/{cid}.jsonl"
    if interrupted:
        def stop_before_commit(*args, **kwargs):
            raise RuntimeError("interrupted after put")

        monkeypatch.setattr(store, "record_raw", stop_before_commit)
        with pytest.raises(RuntimeError, match="interrupted after put"):
            store.publish_raw(cid, org, team, first_key, b"first", objects)
        assert objects.get(first_key) == b"first"
    else:
        assert store.publish_raw(cid, org, team, first_key, b"first", objects)
        compaction = store.get_compaction(cid, org)
        assert compaction is not None
        store.ingest_compaction(compaction, org_id=org, team_id="new")
        assert store.publish_raw(cid, org, "new", f"{org}/new/{cid}.jsonl", b"second", objects)
        published = store.get_raw_key(cid, org)
        assert published is not None and objects.get(published) == b"second"

    # Frozen v0.7.9 selective purge: read only the first raw_transcript for
    # this compaction, delete that blob, then drop its pointer and digest.
    with legacy_db.begin() as db:
        params = {"cid": cid, "org": org}
        row = db.execute(text("SELECT id, object_key FROM raw_transcript "
                              "WHERE compaction_id=:cid AND org_id=:org LIMIT 1"), params).one()
        assert objects.delete(row.object_key)
        db.execute(text("DELETE FROM raw_transcript WHERE id=:id"), {"id": row.id})
        db.execute(text("DELETE FROM released_compaction WHERE id=:id"), {"id": f"{org}::{cid}"})
    assert objects.get(first_key) is None
    assert objects.get(f"{org}/new/{cid}.jsonl") is None
    assert store.raw_object_keys(org) == []


@pytest.mark.parametrize("whole_org", [True, False], ids=["tenant", "compaction"])
def test_unrelated_identity_write_during_delayed_delete(legacy_db, tmp_path, whole_org):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from manthana.server import ServerStore
    from manthana.server.migrations.runner import migrate
    from manthana.server.purge import PurgeSelector, delete_org, purge

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    store.create_org("other", "Other")
    objects = FileObjectStore(tmp_path / "raw")
    org, cid, team = "legacy-org", "legacy-digest", "legacy-team"
    key = f"{org}/{team}/{cid}.jsonl"
    assert store.publish_raw(cid, org, team, key, b"raw", objects)
    deleting, resume = Event(), Event()

    class DelayedDelete:
        get = objects.get
        put = objects.put

        def delete(self, key):
            deleting.set()
            assert resume.wait(timeout=10)
            return objects.delete(key)

    with ThreadPoolExecutor(3) as pool:
        if whole_org:
            deletion = pool.submit(delete_org, store, DelayedDelete(), org_id=org, confirm=True)
        else:
            deletion = pool.submit(purge, store, DelayedDelete(), org_id=org, confirm=True,
                                   selector=PurgeSelector(contains="migration"))
        try:
            assert deleting.wait(timeout=5)
            retry = pool.submit(store.publish_raw, cid, org, team, key, b"late", objects)
            unrelated = pool.submit(store.upsert_identity, "google:other", email="a@example.org",
                                    org_id="other", role="founder")
            unrelated.result(timeout=3)
            assert objects.get(key) == b"raw"
        finally:
            resume.set()
        assert deletion.result(timeout=5).error is None
        assert retry.result(timeout=5) is None
    assert objects.get(key) is None
    assert store.get_identity("google:other") is not None
