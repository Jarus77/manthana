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
from manthana.server.storage import make_object_store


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
        transaction = writer.raw_transaction

        @contextmanager
        def pause_after_reservation(org_id):
            with transaction(org_id) as db:
                yield db
            if not ready.is_set():
                pause()

        monkeypatch.setattr(writer, "raw_transaction", pause_after_reservation)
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
        assert upload.result(timeout=10) is (not purge_first)
        assert deletion.result(timeout=10).error is None
    assert objects.get(key) is None
    assert eraser.raw_object_keys("acme") == []
