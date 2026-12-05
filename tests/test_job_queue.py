"""Durable SQL claims and transactional effects. SPDX-License-Identifier: AGPL-3.0-or-later"""

import os
import selectors
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from manthana.server.db import create_db_engine
from manthana.server.jobs import LeaseLost, latest_mine, lookup_active_mine, open_queue
from manthana.server.migrations.runner import migrate, require_head
from sqlalchemy import inspect, text


@pytest.mark.parametrize("previous", [None, "0005_audit"])
def test_jobs_migration(db_engine, previous):
    if previous:
        migrate(db_engine, previous)
    for _ in range(2):
        assert migrate(db_engine, "0006_jobs") == "0006_jobs"
    assert {"jobs", "job_receipts", "schedule_cursors"} <= set(inspect(db_engine).get_table_names())


def race(fn):
    gate = Barrier(2, timeout=5)

    def run(i):
        gate.wait()
        return fn(i)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, i) for i in range(2)]
        return [f.result(timeout=10) for f in futures]


def test_contended_enqueue_and_claim(head_store):
    store = head_store
    store.create_org("system", "System")
    queue = open_queue(store.engine)
    ids = race(lambda _: queue.enqueue("system", "sweep", "once", {"n": 1}))
    assert ids[0] == ids[1]
    with pytest.raises(ValueError):
        queue.enqueue("system", "sweep", "once", {"n": 2})
    leases = [lease for lease in race(lambda i: queue.claim(str(i))) if lease]
    assert len(leases) == 1 and leases[0].id == ids[0]
    assert queue.enqueue(None, "sweep", "once", {}) != ids[0]
    with pytest.raises(ValueError):
        queue.enqueue(None, "sweep", "bad", {"customer": "data"})
    system = queue.claim("worker")
    assert system and system.org_id is None
    with pytest.raises(ValueError):
        queue.finish(system, {"customer": "data"})


def test_pg_claim_skips_locked_first_job(head_store):
    if head_store.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    queue = open_queue(head_store.engine)
    a = queue.enqueue(None, "tick", "a", {})
    b = queue.enqueue(None, "tick", "b", {})
    with head_store.transaction() as db, ThreadPoolExecutor(1) as pool:
        db.execute(text("SELECT id FROM jobs WHERE id=:id FOR UPDATE"), {"id": a}).one()
        future = pool.submit(queue.claim, "other")
        try:
            lease = future.result(timeout=3)
            assert lease and lease.id == b
        finally:
            db.rollback()  # unblock the contender even if its timeout assertion failed


def test_expiry_fences_effects_and_reclaim(head_store):
    now = [1000]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    head_store.create_org("org", "Org")
    jid = queue.enqueue("org", "work", "key", {})
    lease = queue.claim("old")
    assert lease and lease.id == jid
    def publish_once(owner):
        with head_store.transaction() as db:
            if queue.record_receipt(db, owner, "published"):
                db.execute(text("UPDATE org SET name=name || '!' WHERE id='org'"))

    publish_once(lease)
    now[0] += 59
    assert queue.renew(lease)
    now[0] += 59
    assert queue.claim("new") is None
    now[0] += 1
    assert not queue.renew(lease)
    assert not queue.finish(lease, {})
    assert not queue.fail(lease, "late")
    new = queue.claim("new")
    assert new and new.attempt == 2 and new.token != lease.token
    publish_once(new)
    assert head_store.get_org("org").name == "Org!"
    with head_store.transaction() as db:
        with pytest.raises(LeaseLost):
            queue.guard(db, lease)
        queue.guard(db, new)
    assert not queue.finish(lease, {})
    assert not queue.fail(lease, "late")
    with pytest.raises(RuntimeError), head_store.transaction() as db:
        assert queue.record_receipt(db, new, "item")
        assert queue.finish(new, {"total": 1}, db=db)
        raise RuntimeError("abort effect")
    with head_store.transaction() as db:
        assert queue.record_receipt(db, new, "item")
        assert not queue.record_receipt(db, new, "item")
        assert queue.finish(new, {"total": 1}, db=db)
    assert not queue.finish(new, {"total": 2})
    row = queue.get(jid)
    assert row and row.state == "done" and row.result == {"total": 1}


def test_retry_progression_and_dead_fifth_attempt(head_store):
    now = [1000]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    jid = queue.enqueue(None, "tick", "once", {})
    for attempt, delay in enumerate((5, 10, 20, 40, None), start=1):
        lease = queue.claim("worker")
        assert lease and lease.attempt == attempt
        assert queue.fail(lease, "Bearer private-token")
        row = queue.get(jid)
        assert row and row.error and "private-token" not in row.error
        if delay is not None:
            now[0] += delay - 1
            assert queue.claim("early") is None
            now[0] += 1
    row = queue.get(jid)
    assert row and row.state == "dead"
    now[0] += 600
    assert queue.claim("late") is None


def test_expired_final_attempt_does_not_starve_next_job(head_store):
    now = [0]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    jid = queue.enqueue(None, "tick", "first", {})
    for attempt in range(1, 6):
        lease = queue.claim("worker")
        assert lease and lease.attempt == attempt
        now[0] += 60
    other = queue.enqueue(None, "tick", "next", {})
    lease = queue.claim("worker")
    assert lease and lease.id == other
    row = queue.get(jid)
    assert row and row.state == "dead"


def test_legacy_phase_disables_queue(legacy_db):
    migrate(legacy_db)
    require_head(legacy_db)
    queue = open_queue(legacy_db)
    with pytest.raises(RuntimeError):
        queue.enqueue(None, "sweep", "key", {})
    assert queue.claim("worker") is None


def test_schedule_due_atomic_and_monotone(head_store):
    now = [100]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    head_store.create_org("org", "Org")
    with pytest.raises(RuntimeError), head_store.transaction() as db:
        assert queue.schedule_due("org", "sweep", 30, {}, db=db)
        raise RuntimeError("rollback cursor and job")
    assert queue.claim("worker") is None
    ids = race(lambda _: queue.schedule_due("org", "sweep", 30, {}))
    assert len([jid for jid in ids if jid]) == 1
    now[0] = 129
    assert queue.schedule_due("org", "sweep", 30, {}) is None
    now[0] = 130
    assert queue.schedule_due("org", "sweep", 30, {}) not in [None, *ids]


def test_active_mine_unique_and_delegation_persisted(head_store):
    now = [100]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    head_store.create_org("org", "Org")
    jid = queue.enqueue(
        "org",
        "mine",
        "first",
        {},
        initiating_uid="user",
        grant_fingerprint="a" * 64,
        grant_expires_at=900,
    )
    with pytest.raises(ValueError):
        queue.enqueue("org", "mine", "second", {})
    with pytest.raises(ValueError):
        queue.enqueue("org", "mine", "first", {})
    with head_store.transaction() as db:
        row = lookup_active_mine(db, "org")
        assert row and row.id == jid and row.initiating_uid == "user"
        assert row.grant_fingerprint == "a" * 64 and row.grant_expires_at == 900
    lease = queue.claim("worker")
    assert lease and queue.finish(lease, {})
    with head_store.transaction() as db:
        assert lookup_active_mine(db, "org") is None
        latest = latest_mine(db, "org")
        assert latest and latest.id == jid
    now[0] += 1
    second = queue.enqueue("org", "mine", "second", {})
    with head_store.transaction() as db:
        latest = latest_mine(db, "org")
        assert latest and latest.id == second


def test_sqlite_process_slot_survives_contender_and_releases_on_death(tmp_path):
    path = tmp_path / "server.sqlite"
    alias = tmp_path / "alias.sqlite"
    alias.symlink_to(path)
    url = f"sqlite:///{path}"
    script = """
import sys
from manthana.server.db import create_db_engine
from manthana.server.jobs import open_queue
with open_queue(create_db_engine(sys.argv[1])).worker_slot():
    print("locked", flush=True)
    sys.stdin.read()
"""
    engine = create_db_engine(f"sqlite:///{alias}")
    try:
        with subprocess.Popen(
            [sys.executable, "-c", script, url],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=os.environ,
        ) as holder:
            try:
                assert holder.stdout
                with selectors.DefaultSelector() as selector:
                    selector.register(holder.stdout, selectors.EVENT_READ)
                    assert selector.select(timeout=8)
                assert holder.stdout.readline().strip() == "locked"
                for _ in range(2):
                    with pytest.raises(RuntimeError), open_queue(engine).worker_slot():
                        pytest.fail("contender acquired the held slot")
            finally:
                holder.kill()
                holder.wait(timeout=5)
        with open_queue(engine).worker_slot():
            pass
    finally:
        engine.dispose()
