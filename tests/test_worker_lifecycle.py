"""Durable scheduler, worker ownership and shutdown. SPDX-License-Identifier: AGPL-3.0-or-later"""

import os
import selectors
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep

import pytest
from manthana.server import ServerConfig, ServerStore
from manthana.server.app import build_default_app
from manthana.server.cli import app
from manthana.server.db import create_db_engine
from manthana.server.jobs import open_queue
from manthana.server.migrations.runner import migrate
from manthana.server.storage import make_object_store
from manthana.server.tables import JobRow, ScheduleCursorRow
from sqlalchemy import text
from sqlmodel import col, select
from typer.testing import CliRunner


@pytest.fixture
def worker_env(monkeypatch):
    for key in os.environ.copy():
        if key.startswith("MANTHANA_SERVER_") and key != "MANTHANA_SERVER_DB_URL":
            monkeypatch.delenv(key)
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", "s" * 48)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "worker-test-secret")


def test_idle_once_and_one_shot_commands(db_engine, worker_env, monkeypatch):
    monkeypatch.setenv("MANTHANA_SERVER_PROCESS_ROLE", "worker")
    runner = CliRunner()
    for command in (["migrate"], ["activate-foundation"], ["worker", "--once"]):
        result = runner.invoke(app, command)
        assert result.exit_code == 0, result.output
    with ServerStore(db_engine).transaction() as db:
        assert not db.exec(select(JobRow)).all()


@pytest.mark.parametrize("role, command", [("api", "worker"), ("worker", "serve"),
                                           ("invalid", "worker")])
def test_wrong_process_role_rejected(db_engine, worker_env, monkeypatch, role, command):
    monkeypatch.setenv("MANTHANA_SERVER_PROCESS_ROLE", role)
    result = CliRunner().invoke(app, [command])
    assert result.exit_code != 0
    assert "MANTHANA_SERVER_PROCESS_ROLE" in result.output


def test_image_api_entrypoint_checks_role(db_engine, worker_env, monkeypatch):
    monkeypatch.setenv("MANTHANA_SERVER_PROCESS_ROLE", "worker")
    with pytest.raises(ValueError, match="MANTHANA_SERVER_PROCESS_ROLE"):
        build_default_app()


def test_concurrent_schedulers_coalesce_and_respect_intervals(head_store, worker_env, monkeypatch):
    from manthana.server.worker import schedule_due

    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_CONSOLIDATION", "1")
    monkeypatch.setenv("MANTHANA_SERVER_CONSOLIDATE_INTERVAL", "30")
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_PROJECT_OVERVIEW", "1")
    config = ServerConfig.from_env()
    queue = open_queue(head_store.engine)
    gate = Barrier(2, timeout=5)

    def tick():
        gate.wait()
        schedule_due(queue, config, 100)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(tick) for _ in range(2)]
        for future in futures:
            future.result(timeout=8)

    def cursors():
        with head_store.transaction() as db:
            return {r.kind: r.next_due for r in db.exec(select(ScheduleCursorRow))}

    assert cursors() == {"consolidate": 130, "overview": 3700}
    leases = [queue.claim("worker"), queue.claim("worker")]
    assert all(lease and lease.org_id is None and lease.payload == {} for lease in leases)
    assert queue.claim("extra") is None
    # One pass stays blocked while several ticks elapse.
    for lease in leases:
        if lease and lease.kind == "overview":
            assert queue.finish(lease, {})
    schedule_due(queue, config, 4090)
    assert cursors() == {"consolidate": 4120, "overview": 7690}
    overdue = queue.claim("worker")
    assert overdue and overdue.kind == "overview"
    assert queue.claim("extra") is None
    for lease in leases:
        if lease and lease.kind == "consolidate":
            assert queue.finish(lease, {})
    schedule_due(queue, config, 4119)
    assert queue.claim("early") is None
    schedule_due(queue, config, 4120)
    due = queue.claim("worker")
    assert due and due.kind == "consolidate"


def test_worker_waits_for_cutover(legacy_db, worker_env, monkeypatch):
    from manthana.server.worker import run_worker

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with store.transaction() as db:
        db.add(JobRow(id="seed", scope="system", org_id=None, kind="enrich", key="seed",
                      payload={}, state="queued", attempts=0, created_at=0, available_at=0))
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_CONSOLIDATION", "1")
    assert run_worker(ServerConfig.from_env(), once=True) == 0
    with store.transaction() as db:
        assert not db.exec(select(ScheduleCursorRow)).all()
        assert [(j.id, j.attempts) for j in db.exec(select(JobRow))] == [("seed", 0)]


def test_once_dispatches_one_scoped_job(head_store, worker_env, monkeypatch):
    from manthana.server import pass_jobs, worker

    queue = open_queue(head_store.engine)
    head_store.create_org("acme", "Acme")
    first = queue.enqueue("acme", "enrich", "admin", {"org_id": "acme"})
    second = queue.enqueue("acme", "overview", "wrong-scope", {"org_id": "other"})
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_CONSOLIDATION", "1")

    def handler(lease, store, config, blobs):
        assert lease.org_id == lease.payload["org_id"]
        with store.transaction() as db:
            queue.guard(db, lease)
        return {"enriched": 2}

    monkeypatch.setitem(pass_jobs.HANDLERS, "enrich", handler)
    monkeypatch.setitem(pass_jobs.HANDLERS, "overview", lambda *_: {"written": 1})
    # Give the two admin jobs deterministic priority over newly scheduled work.
    with head_store.transaction() as db:
        db.execute(text("UPDATE jobs SET available_at=CASE WHEN id=:id THEN 0 ELSE 1 END"),
                   {"id": first})
    assert worker.run_worker(ServerConfig.from_env(), once=True) == 0
    result = queue.get(first)
    assert result and result.state == "done" and result.result == {"enriched": 2}
    other = queue.get(second)
    assert other and other.attempts == 0
    with head_store.transaction() as db:
        periodic = db.exec(select(JobRow).where(col(JobRow.org_id).is_(None))).one()
        assert periodic.kind == "consolidate" and periodic.state == "queued"
    worker.run_worker(ServerConfig.from_env(), once=True)
    other = queue.get(second)
    assert other and other.state == "queued" and other.error and other.attempts == 1


@pytest.mark.parametrize("termination", [signal.SIGTERM, signal.SIGKILL, "lease_expired"])
def test_blocked_handler_renews_and_recovers(tmp_path, worker_env, monkeypatch, termination):
    url = f"sqlite:///{tmp_path / 'worker.sqlite'}"
    monkeypatch.setenv("MANTHANA_SERVER_DB_URL", url)
    # System enrich jobs only dispatch while enrichment is enabled.
    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_ENRICHMENT", "1")
    monkeypatch.setenv("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    monkeypatch.setenv("MANTHANA_SERVER_RAW_DIR", str(tmp_path / "raw"))
    engine = create_db_engine(url)
    script = """
from threading import Event
from manthana.server import pass_jobs, worker
from manthana.server.config import ServerConfig
def slow(*args):
    print("provider waiting", flush=True)
    Event().wait(30)
    return {}
pass_jobs.HANDLERS["enrich"] = slow
worker.HEARTBEAT_SECONDS = 0.1
raise SystemExit(worker.run_worker(ServerConfig.from_env()))
"""
    try:
        migrate(engine)
        store = ServerStore(engine)
        queue = open_queue(engine)
        first = queue.enqueue(None, "enrich", "first", {})
        with subprocess.Popen([sys.executable, "-c", script], text=True,
                              stdout=subprocess.PIPE) as child:
            try:
                assert child.stdout
                with selectors.DefaultSelector() as sel:
                    sel.register(child.stdout, selectors.EVENT_READ)
                    assert sel.select(timeout=10)
                assert child.stdout.readline().strip() == "provider waiting"
                second = queue.enqueue(None, "enrich", "second", {})
                with pytest.raises(RuntimeError, match="SQLite worker slot"), queue.worker_slot():
                    pytest.fail("second worker acquired a live worker's slot")
                initial = queue.get(first)
                assert initial and initial.state == "running"
                deadline = monotonic() + 3
                while True:
                    current = queue.get(first)
                    if current and current.available_at > initial.available_at:
                        break
                    assert monotonic() < deadline, "blocked provider starved lease renewal"
                    sleep(0.02)
                if termination == "lease_expired":
                    # A suspended worker may resume after its lease expires.
                    with store.transaction() as db:
                        db.execute(text("UPDATE jobs SET available_at=0 WHERE id=:id"),
                                   {"id": first})
                    assert child.wait(timeout=5) == 1
                else:
                    child.send_signal(termination)
                    assert child.wait(timeout=5) == (0 if termination == signal.SIGTERM else -9)
            finally:
                child.kill()
                child.wait(timeout=5)

        with queue.worker_slot():
            other = queue.get(second)
            assert other and other.attempts == 0
            row = queue.get(first)
            assert row
            if termination == signal.SIGTERM:
                assert row.state == "queued" and row.token is None and row.error == "cancelled"
            else:
                assert row.state == "running"
            # Advance DB time past the retry / expired lease and reclaim the original work.
            later = open_queue(store.engine, clock=lambda _: row.available_at + 61)
            # With enrichment on, the worker may also have scheduled its periodic pass.
            for _ in range(3):
                lease = later.claim("successor")
                assert lease and later.finish(lease, {})
                if lease.id == first:
                    assert lease.attempt == 2 and lease.token != initial.token
                    break
            else:
                pytest.fail("original job was lost")
    finally:
        engine.dispose()


def test_stop_during_claim_releases_without_spending_attempt(head_store, worker_env, monkeypatch):
    from manthana.server import pass_jobs, worker

    queue = open_queue(head_store.engine)
    head_store.create_org("acme", "Acme")
    job = queue.enqueue("acme", "enrich", "admin", {"org_id": "acme"})
    with head_store.transaction() as db:
        db.execute(text("UPDATE jobs SET attempts=4 WHERE id=:id"), {"id": job})
    calls = []
    monkeypatch.setitem(pass_jobs.HANDLERS, "enrich", lambda *a: calls.append(a) or {})
    lease = queue.claim("w1")
    assert lease is not None and lease.attempt == 5

    config = ServerConfig.from_env()
    ok = worker._handle(queue, lease, head_store, config, make_object_store(config), lambda: True)

    assert ok is False and calls == []
    row = queue.get(job)
    assert row and row.state == "queued" and row.attempts == 4 and row.error is None
    assert row.token is None and row.worker is None


def test_disabled_system_pass_is_not_dispatched(head_store, worker_env, monkeypatch):
    from manthana.server import pass_jobs, worker

    monkeypatch.setenv("MANTHANA_SERVER_ENABLE_CONSOLIDATION", "1")
    queue = open_queue(head_store.engine)
    worker.schedule_due(queue, ServerConfig.from_env())
    calls = []
    monkeypatch.setitem(pass_jobs.HANDLERS, "consolidate", lambda *a: calls.append(a) or {})

    monkeypatch.delenv("MANTHANA_SERVER_ENABLE_CONSOLIDATION")
    disabled = ServerConfig.from_env()
    lease = queue.claim("w1")
    assert lease is not None and lease.kind == "consolidate" and lease.org_id is None
    assert worker._handle(
        queue, lease, head_store, disabled, make_object_store(disabled), lambda: False
    ) is True
    assert calls == []
    row = queue.get(lease.id)
    assert row and row.state == "done" and row.result == {}


def test_tenant_one_shot_runs_even_when_periodic_pass_disabled(head_store, worker_env, monkeypatch):
    from manthana.server import pass_jobs, worker

    queue = open_queue(head_store.engine)
    head_store.create_org("acme", "Acme")
    job = queue.enqueue("acme", "consolidate", "admin", {"org_id": "acme"})
    monkeypatch.setitem(pass_jobs.HANDLERS, "consolidate", lambda *a: {"consolidated": 1})
    lease = queue.claim("w1")
    assert lease is not None and lease.id == job
    config = ServerConfig.from_env()
    blobs = make_object_store(config)
    assert worker._handle(queue, lease, head_store, config, blobs, lambda: False)
    row = queue.get(job)
    assert row and row.state == "done" and row.result == {"consolidated": 1}
