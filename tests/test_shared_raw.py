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
