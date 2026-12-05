"""Deploy-facing server bits: /readyz probe + S3/MinIO endpoint config.

Hermetic — no Docker, no boto3 (the S3 store is exercised with an injected fake
client), no network.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.llm import MockProvider
from manthana.server.storage import InMemoryObjectStore, S3ObjectStore, make_object_store


def _client() -> tuple[TestClient, ServerStore]:
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    store = ServerStore.open("sqlite://")
    client = TestClient(create_app(config, store, InMemoryObjectStore(), MockProvider("{}")))
    return client, store


# ── readiness / liveness ────────────────────────────────────────────────────
def test_readyz_ok_when_db_reachable() -> None:
    client, _ = _client()
    resp = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"


def test_healthz_liveness() -> None:
    client, _ = _client()
    # Liveness is `status: ok`; the version fields ride along for the agent's update
    # check, so assert the contract rather than the exact shape of the body.
    assert client.get("/healthz").json()["status"] == "ok"


def test_store_ping_true_on_live_engine() -> None:
    _, store = _client()
    assert store.ping() is True


# ── S3 / MinIO endpoint config ──────────────────────────────────────────────
def test_config_reads_s3_endpoint_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "s3")
    monkeypatch.setenv("MANTHANA_SERVER_S3_BUCKET", "manthana-raw")
    monkeypatch.setenv("MANTHANA_SERVER_S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("MANTHANA_SERVER_S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("MANTHANA_SERVER_S3_SECRET_KEY", "sk")
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")  # non-default (rejection guard)
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    cfg = ServerConfig.from_env()
    assert cfg.object_store == "s3"
    assert cfg.s3_endpoint_url == "http://minio:9000"
    assert cfg.s3_access_key == "ak" and cfg.s3_secret_key == "sk"


class _FakeS3:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803 - boto3 kwargs
        self.store[(Bucket, Key)] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3 kwargs
        data = self.store[(Bucket, Key)]

        class _Body:
            def read(self) -> bytes:
                return data

        return {"Body": _Body()}


def test_s3_object_store_roundtrips_with_injected_client() -> None:
    client = _FakeS3()
    s3 = S3ObjectStore("bucket", client=client)
    assert s3.put("raw/k", b"payload") == "raw/k"
    assert client.store == {("bucket", "raw/k"): b"payload"}
    assert s3.get("raw/k") == b"payload"
    assert s3.get("missing") is None


def test_make_object_store_memory_by_default() -> None:
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    assert isinstance(make_object_store(cfg), InMemoryObjectStore)


def test_make_object_store_s3_requires_bucket() -> None:
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", object_store="s3")
    with pytest.raises(ValueError):
        make_object_store(cfg)  # raises before any boto3 import


# ── founder-query audit log ─────────────────────────────────────────────────
def test_founder_queries_are_audited() -> None:
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    store = ServerStore.open("sqlite://")
    store.create_org("o1", "Acme")
    client = TestClient(create_app(config, store, InMemoryObjectStore(), MockProvider("{}")))
    admin = {"X-Admin-Token": "adm"}

    client.post("/v1/founder/query", json={"org_id": "o1", "query": "what shipped?"}, headers=admin)
    client.post("/v1/founder/query", json={"org_id": "o1", "query": "any blockers?"}, headers=admin)

    resp = client.get("/v1/admin/audit", params={"org_id": "o1"}, headers=admin)
    assert resp.status_code == 200
    entries = resp.json()["entries"]
    assert len(entries) == 2
    assert {e["query"] for e in entries} == {"what shipped?", "any blockers?"}
    assert all(e["insufficient"] for e in entries)  # no data seeded -> withheld, still audited


def test_audit_requires_admin_token() -> None:
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    store = ServerStore.open("sqlite://")
    client = TestClient(create_app(config, store, InMemoryObjectStore(), MockProvider("{}")))
    assert client.get("/v1/admin/audit", params={"org_id": "o1"}).status_code == 401


# ── published-image references stay consistent ───────────────────────────────
#
# Two independent drifts happened here, both silent and both only discoverable by
# trying to deploy: the compose files and the k8s manifest named an image owner
# that never published anything, and the k8s tag sat at 0.2.0 through four
# releases. Nothing failed — `docker compose pull` just 404s at the worst moment.
# These pin the invariants: one image path everywhere, and the pinned tags are the
# version this tree actually is.
_GHCR = re.compile(r"ghcr\.io/[\w.-]+/manthana-server")
_GHCR_TAGGED = re.compile(r"ghcr\.io/[\w.-]+/manthana-server:([\w.]+)")

_IMAGE_FILES = (
    "docker-compose.prod.yml",
    "deploy/k8s/deployment.yaml",
    "server/src/manthana/server/deploy_templates.py",
)


def _uncommented(text: str) -> str:
    """Drop comment lines before matching.

    Comments legitimately show alternative registries (the `MANTHANA_IMAGE=ghcr.io/
    your-org/…` fork example), and a doc example disagreeing with the real value is
    not the drift this guards against.
    """
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".github").is_dir():
            return parent
    raise AssertionError("repo root not found")


def test_every_deploy_file_names_the_same_published_image() -> None:
    root = _repo_root()
    found = {
        name: set(_GHCR.findall(_uncommented((root / name).read_text())))
        for name in _IMAGE_FILES
        if (root / name).exists()
    }
    assert found, "no deploy files found — did paths move?"
    paths = {p for names in found.values() for p in names}
    assert len(paths) == 1, f"deploy files disagree on the image path: {found}"

    # …and it must be what the publishing workflow pushes. The workflow derives the
    # owner from the repository, so we can only assert the repository segment here —
    # but that is the half that was never wrong. The owner is asserted by equality
    # across files above, which is what actually broke.
    workflow = (root / ".github/workflows/publish-image.yml").read_text()
    assert "manthana-server" in workflow
    assert next(iter(paths)).endswith("/manthana-server")


def test_pinned_image_tags_match_the_packaged_version() -> None:
    """The version is read from pyproject, NOT importlib.metadata.

    The installed distribution's metadata is a snapshot of the last `uv sync`, so
    during a version bump it still reports the OLD number and this test fails on
    correctly-bumped files — which is precisely when you least want a spurious
    failure. The file on disk is what "this tree is".
    """
    root = _repo_root()
    text = (root / "server/pyproject.toml").read_text()
    match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
    assert match, "server/pyproject.toml has no version"
    expected = match.group(1)

    for name in _IMAGE_FILES:
        path = root / name
        if not path.exists():
            continue
        for tag in _GHCR_TAGGED.findall(_uncommented(path.read_text())):
            assert tag == expected, f"{name} pins :{tag}, but this tree is {expected}"


def test_doctor_rejects_process_local_raw_for_persistent_enrichment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    from manthana.server import cli
    from typer.testing import CliRunner

    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", f"sqlite:///{tmp_path / 'server.db'}")
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "memory")
    runner = CliRunner()
    assert runner.invoke(cli.app, ["migrate"]).exit_code == 0
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_ENRICHMENT", "1")
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 1
    assert "MANTHANA_SERVER_OBJECT_STORE" in result.output

    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", "sqlite://")
    assert isinstance(make_object_store(ServerConfig.from_env()), InMemoryObjectStore)


def test_quickstart_keeps_persisted_credentials_out_of_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    import uvicorn
    from manthana.server import cli
    from manthana.server.config import persisted_secrets
    from typer.testing import CliRunner

    for key in ("DB_URL", "JWT_SECRET", "ADMIN_TOKEN"):
        monkeypatch.delenv("MANTHANA_SERVER_" + key, raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    result = CliRunner().invoke(cli.app, ["quickstart", "--data", str(tmp_path)])
    assert result.exit_code == 0, result.output
    jwt, admin = persisted_secrets(tmp_path)
    assert admin not in result.output and jwt not in result.output
    assert "server-secrets.toml" in result.output


def test_pilot_user_token_honors_session_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import time

    from manthana.server import cli
    from manthana.server.auth import verify_user_session
    from typer.testing import CliRunner

    for name in ("JWT_SECRET", "ADMIN_TOKEN", "DB_URL"):
        monkeypatch.delenv("MANTHANA_SERVER_" + name, raising=False)
    monkeypatch.setenv("MANTHANA_SERVER_SESSION_DAYS", "1")
    runner = CliRunner()
    issue = [
        "user-token", "--data", str(tmp_path), "--org", "one", "--user-id", "pilot",
        "--role", "founder",
    ]
    assert runner.invoke(cli.app, issue).exit_code != 0
    assert not (tmp_path / "server-secrets.toml").exists()
    assert runner.invoke(cli.app, ["migrate", "--data", str(tmp_path)]).exit_code == 0
    config = cli._resolve_config(str(tmp_path))
    store = ServerStore.open(config.db_url)
    try:
        store.create_org("one", "One")
    finally:
        store.engine.dispose()
    before = int(time.time())
    result = runner.invoke(cli.app, issue)
    assert result.exit_code == 0
    expires = verify_user_session(config.jwt_secret, result.stdout.strip()).expires_at
    assert before + 86400 <= expires <= int(time.time()) + 86400


@pytest.mark.parametrize("problem", ["regular-file", "read-only", "blocked-lock"])
def test_doctor_checks_filesystem_writability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str,
):
    import os

    from manthana.server import cli
    from typer.testing import CliRunner

    root = tmp_path / "raw"
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    monkeypatch.setenv("MANTHANA_SERVER_RAW_DIR", str(root))
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_ENRICHMENT", str(int(problem == "read-only")))
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", "sqlite://")
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")
    runner = CliRunner()
    if problem == "regular-file":
        root.touch()
    elif problem == "blocked-lock":
        (root / ".manthana-upload.lock").mkdir(parents=True)
    else:
        root.mkdir(mode=0o500)
        if os.access(root, os.W_OK):
            pytest.skip("process can override read-only directory permissions")
    try:
        result = runner.invoke(cli.app, ["doctor"])
        assert result.exit_code == 1
        assert "✗ object store" in result.output
    finally:
        root.chmod(0o700)
    if root.is_file():
        root.unlink()
    elif problem == "blocked-lock":
        (root / ".manthana-upload.lock").rmdir()
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0
    assert "✓ object store" in result.output
    assert all(p.name == ".manthana-upload.lock" and p.stat().st_size == 0 for p in root.iterdir())


@pytest.mark.parametrize(("backend", "error"), [
    ("filesytem", "MANTHANA_SERVER_OBJECT_STORE"),
    ("s3", "✗ object store"),
])
def test_doctor_rejects_invalid_backend_without_enrichment(
    monkeypatch: pytest.MonkeyPatch, backend: str, error: str,
):
    from manthana.server import cli
    from typer.testing import CliRunner

    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", "sqlite://")
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "x" * 40)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "adm")
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_ENRICHMENT", "0")
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", backend)
    monkeypatch.delenv("MANTHANA_SERVER_S3_BUCKET", raising=False)
    result = CliRunner().invoke(cli.app, ["doctor"])
    assert result.exit_code == 1
    assert error in result.output
