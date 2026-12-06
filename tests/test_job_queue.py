"""Durable SQL claims and transactional effects. SPDX-License-Identifier: AGPL-3.0-or-later"""

import os
import selectors
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep

import pytest
from manthana.server import ServerConfig, ServerStore
from manthana.server.auth import issue_user_session
from manthana.server.db import create_db_engine
from manthana.server.directory import activate_foundation
from manthana.server.identity import provision_named_seat
from manthana.server.jobs import LeaseLost, latest_mine, lookup_active_mine, open_queue
from manthana.server.migrations.runner import migrate, require_head
from manthana.server.permissions import resolve_principal
from manthana.server.tables import JobRow, OrgRow
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import OperationalError


@pytest.mark.parametrize("previous", [None, "0005_audit"])
def test_jobs_migration(db_engine, previous):
    if previous:
        migrate(db_engine, previous)
    for _ in range(2):
        assert migrate(db_engine, "0006_jobs") == "0006_jobs"
    assert {"jobs", "job_receipts", "schedule_cursors"} <= set(inspect(db_engine).get_table_names())


def test_receipt_owner_upgrade_preserves_effects_and_fences_old_grants(db_engine):
    migrate(db_engine, "0006_jobs")
    store = ServerStore(db_engine)
    store.create_org("alpha", "Alpha")
    with store.transaction() as db:
        db.execute(text("""
            INSERT INTO jobs (id, org_id, scope, kind, key, state, payload, created_at,
                              available_at, attempts, initiating_uid, grant_fingerprint,
                              grant_expires_at, token, worker)
            VALUES ('mine', 'alpha', 'org:alpha', 'mine', 'first', 'running', '{}', 0,
                    60, 1, 'user', :fingerprint, 900, 'old-token', 'old-worker')
        """), {"fingerprint": "a" * 64})
        db.execute(text("INSERT INTO job_receipts (job_id, item_key) VALUES ('mine', 'item')"))
    assert store.org_footprint("alpha")["job_receipts"] == 1
    # Purge rehearsals also run on the original revision.
    with store.transaction() as db:
        assert store.delete_org("alpha", db=db)["job_receipts"] == 1
        db.rollback()
    for _ in range(2):
        assert migrate(db_engine, "0006_receipt_owners") == "0006_receipt_owners"
    with store.transaction() as db:
        assert db.execute(text("SELECT job_id, org_id, item_key FROM job_receipts")).one() == (
            "mine", "alpha", "item"
        )
    queue = open_queue(db_engine)
    row = queue.get("mine")
    assert row and row.state == "dead" and row.token is None and row.error == "unauthorized"
    assert store.delete_org("alpha")["job_receipts"] == 1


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


def test_tenant_guard_locks_org_before_receipt_and_purge(head_store):
    if head_store.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    queue = open_queue(head_store.engine)
    head_store.create_org("org", "Org")
    queue.enqueue("org", "work", "once", {})
    lease = queue.claim("worker")
    assert lease
    with head_store.transaction() as effect:
        queue.guard(effect, lease)
        # Purge must wait at its first row lock, before it can block this receipt's FK.
        with pytest.raises(OperationalError) as blocked, head_store.transaction() as purge:
            purge.execute(text("SELECT id FROM org WHERE id='org' FOR UPDATE NOWAIT"))
        assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
        assert queue.record_receipt(effect, lease, "item")
    assert head_store.delete_org("org")["job_receipts"] == 1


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


def test_system_pass_reclaim_skips_committed_effects_by_org(head_store):
    now = [100]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    for org in ("alpha", "beta"):
        head_store.create_org(org, org)
    jid = queue.schedule_due(None, "enrich", 300, {})
    lease = queue.claim("first")
    assert lease and lease.id == jid
    with head_store.transaction() as db:
        with pytest.raises(ValueError):
            queue.record_receipt(db, lease, "same-item")
        assert queue.record_receipt(db, lease, "same-item", org_id="alpha")
        db.execute(text("UPDATE org SET name=name || '!' WHERE id='alpha'"))

    now[0] += 60
    new = queue.claim("second")
    assert new and new.id == jid and new.attempt == 2
    with head_store.transaction() as db:
        with pytest.raises(LeaseLost):
            queue.record_receipt(db, lease, "late", org_id="beta")
        for org in ("alpha", "beta"):
            if queue.record_receipt(db, new, "same-item", org_id=org):
                db.execute(text("UPDATE org SET name=name || '!' WHERE id=:org"), {"org": org})
    for org in ("alpha", "beta"):
        assert head_store.get_org(org).name == org + "!"
    for invalid in ({"alpha": 1}, {"orgs": ["alpha"]}, {"enriched": "alpha"},
                    {"enriched": True}, {"enriched": -1}):
        with pytest.raises(ValueError):
            queue.finish(new, invalid)
    assert queue.finish(new, {"enriched": 2})
    assert jid
    row = queue.get(jid)
    assert row and row.state == "done" and row.result == {"enriched": 2}
    assert head_store.delete_org("alpha")["job_receipts"] == 1
    with head_store.transaction() as db:
        assert db.execute(text("SELECT job_id, org_id, item_key FROM job_receipts")).all() == [
            (jid, "beta", "same-item")
        ]
    assert queue.get(jid) is not None


def test_tenant_receipt_cannot_name_another_org(head_store):
    for org in ("alpha", "beta"):
        head_store.create_org(org, org)
    queue = open_queue(head_store.engine)
    queue.enqueue("alpha", "work", "once", {})
    lease = queue.claim("worker")
    assert lease
    with head_store.transaction() as db, pytest.raises(ValueError):
        queue.record_receipt(db, lease, "item", org_id="beta")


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
    store = ServerStore(legacy_db)
    queue = open_queue(legacy_db)
    with pytest.raises(RuntimeError, match="requires an active foundation"):
        queue.enqueue(None, "sweep", "key", {})

    job_id = "due-before-activation"
    with store.transaction() as db:
        db.add(JobRow(id=job_id, org_id=None, scope="system", kind="sweep", key="seeded",
                      payload={}, state="queued", created_at=0, available_at=0, attempts=0))
    assert queue.claim("worker") is None
    with store.transaction() as db:
        row = db.get(JobRow, job_id)
        assert row and row.state == "queued" and row.attempts == 0

    activate_foundation(store)
    lease = queue.claim("worker")
    assert lease and lease.id == job_id and lease.attempt == 1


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


def test_due_tenant_schedule_waits_for_org_before_locking_cursor(head_store):
    if head_store.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    now = [100]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    head_store.create_org("org", "Org")
    first = queue.schedule_due("org", "sweep", 30, {})
    assert first
    now[0] += 30

    with ThreadPoolExecutor(1) as pool:
        with head_store.transaction() as purge:
            purge.execute(text("SET LOCAL lock_timeout = '2s'"))
            purge.execute(text("SELECT id FROM org WHERE id='org' FOR UPDATE")).one()
            scheduled = pool.submit(queue.schedule_due, "org", "sweep", 30, {})
            waiting = text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
            deadline = monotonic() + 5
            while not purge.scalar(waiting):
                assert not scheduled.done(), "scheduler finished while the org was locked"
                assert monotonic() < deadline, "scheduler never waited for the org"
                sleep(0.01)

            # The blocked scheduler must leave the committed cursor free for the purge.
            assert head_store.delete_org("org", db=purge)["schedule_cursors"] == 1
            purge.rollback()
        second = scheduled.result(timeout=5)
    assert second and second != first


def test_enqueue_flushes_parent_org_in_effect_transaction(head_store):
    queue = open_queue(head_store.engine)
    with head_store.transaction() as db:
        db.add(OrgRow(id="new", name="New", created_at="2026-01-01T00:00:00Z"))
        jid = queue.enqueue("new", "work", "once", {}, db=db)
    row = queue.get(jid)
    assert row and row.org_id == "new"


def test_sqlite_upserts_work_without_returning(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'queue.sqlite'}")
    try:
        migrate(engine)
        store = ServerStore(engine)
        store.create_org("org", "Org")

        @event.listens_for(engine, "before_cursor_execute")
        def reject_returning(conn, cursor, statement, parameters, context, executemany):
            assert "RETURNING" not in statement.upper()

        now = [100]
        queue = open_queue(engine, clock=lambda db: now[0])
        jid = queue.schedule_due(None, "enrich", 30, {})
        assert jid and queue.enqueue(None, "enrich", "schedule:100", {}) == jid
        assert queue.schedule_due(None, "enrich", 30, {}) is None
        lease = queue.claim("worker")
        assert lease
        with store.transaction() as db:
            assert queue.record_receipt(db, lease, "item", org_id="org")
            assert not queue.record_receipt(db, lease, "item", org_id="org")
        now[0] += 30
        later = queue.schedule_due(None, "enrich", 30, {})
        assert later and later != jid
    finally:
        engine.dispose()


def test_active_mine_unique_and_delegation_persisted(head_store):
    now = [100]
    queue = open_queue(head_store.engine, clock=lambda db: now[0])
    head_store.create_org("org", "Org")
    config = ServerConfig(jwt_secret="s" * 40, admin_token="operator-test-secret")
    with head_store.transaction() as db:
        user = provision_named_seat(db, "org", "user", "founder")
        token = issue_user_session(config.jwt_secret, user_id=user.id, org_id="org",
                                   role="founder", expires_days=1, incarnation=user.incarnation)
    p = resolve_principal(head_store, config, credential=token, ingress="console")
    assert p.revocation_key != p.grant_ref
    jid = queue.enqueue(
        "org",
        "mine",
        "first",
        {},
        initiating_uid=p.user_id,
        grant_fingerprint=p.grant_ref,
        grant_revocation_key=p.revocation_key,
        grant_expires_at=p.expires_at,
    )
    with pytest.raises(ValueError):
        queue.enqueue("org", "mine", "second", {})
    with pytest.raises(ValueError):
        queue.enqueue("org", "mine", "first", {})
    head_store.revoke_token(token)
    with head_store.transaction() as db:
        row = lookup_active_mine(db, "org")
        assert row and row.id == jid and row.initiating_uid == "user"
        assert row.grant_fingerprint == p.grant_ref and row.grant_expires_at == p.expires_at
        assert row.grant_revocation_key == p.revocation_key
        assert head_store.is_grant_revoked(db, row.grant_revocation_key, row.grant_fingerprint)
        assert not head_store.is_grant_revoked(db, p.grant_ref, p.grant_ref)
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
