"""Human accounts across the directory cutover. SPDX-License-Identifier: AGPL-3.0-or-later"""

import pytest
from manthana.server.auth import PendingSignup
from manthana.server.directory import activate_foundation, foundation_phase
from manthana.server.migrations.runner import SchemaMismatch, migrate, require_head
from manthana.server.signup import join_domain_org, provision_org, redeem_invite_join
from manthana.server.store import ServerStore
from sqlalchemy import text


def google(subject):
    from manthana.server.identity import IdentityKey

    return IdentityKey("google", "https://accounts.google.com", subject)


def test_binding_is_subject_based_and_project_roles_are_independent(head_store):
    from manthana.server.identity import IdentityKey, attach_identity, find_user, set_membership

    store = head_store
    for org in ("one", "two"):
        store.create_org(org, org)
    store.upsert_actor("same@example.org", "one", "core")
    store.upsert_identity("google:a", email="same@example.org", org_id="one", role="founder")
    store.upsert_identity("google:b", email="same@example.org", org_id="one", role="engineer")
    with store.transaction() as db:
        a, b = find_user(db, google("a")), find_user(db, google("b"))
        assert a and b and a != b
        assert find_user(db, google("same@example.org")) is None
        slack = IdentityKey("slack", "workspace", "a")
        assert find_user(db, slack) is None
        attach_identity(db, b, slack)
        attach_identity(db, b, slack)
        with pytest.raises(ValueError, match="already"):
            attach_identity(db, a, slack)
        assert find_user(db, slack) == b
        set_membership(db, "two", a, "engineer")
    store.upsert_identity("google:a", email="new@example.org", org_id="one", role="engineer")
    members = {row.id: (row.email, row.role) for row in store.list_identities("one")}
    assert members == {a: ("new@example.org", "founder"), b: ("same@example.org", "engineer")}
    assert store.get_identity("google:a", org_id="two").role == "engineer"
    assert store.set_identity_role(b, "two", "founder") is False
    assert store.set_identity_role(b, "one", "founder") is True
    assert store.set_identity_role("google:a", "two", "founder") is True
    with store.transaction() as db:
        assert find_user(db, google("a")) == a
        assert db.execute(text("SELECT count(*) FROM identity")).scalar_one() == 0
        assert (
            db.execute(
                text("SELECT count(*) FROM project_memberships WHERE capture_actor_id IS NOT NULL")
            ).scalar_one()
            == 0
        )


def test_migration_and_activation_reconcile_current_legacy_rows(legacy_db):
    from manthana.server.identity import find_user

    migrate(legacy_db, "0002_directory")
    with legacy_db.begin() as db:
        db.exec_driver_sql("UPDATE identity SET role='engineer'")
        db.exec_driver_sql(
            "INSERT INTO identity VALUES ('google:gone','private','legacy-org','founder',NULL,'t')"
        )
    assert migrate(legacy_db, "0003_users") == "0003_users"
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with store.transaction() as db:
        uid = find_user(db, google("legacy-founder"))
        assert uid and find_user(db, google("gone"))
    with legacy_db.begin() as db:
        db.exec_driver_sql(
            "UPDATE identity SET role='founder', email='renamed' WHERE id='google:legacy-founder'"
        )
        db.exec_driver_sql("DELETE FROM identity WHERE id='google:gone'")
    store.upsert_identity("google:late", email="renamed", org_id="legacy-org", role="engineer")
    assert store.get_identity("google:late") is not None
    with store.transaction() as db:
        assert find_user(db, google("late")) is None
    activate_foundation(store)
    activate_foundation(store)
    with store.transaction() as db:
        assert find_user(db, google("gone")) is None
        assert find_user(db, google("legacy-founder")) == uid
        assert find_user(db, google("late")) not in (None, uid)
        assert db.execute(text("SELECT count(*) FROM users")).scalar_one() == 2
    founder = store.get_identity("google:legacy-founder")
    assert founder is not None
    assert (founder.email, founder.role, founder.display_name, founder.created_at) == (
        "renamed",
        "founder",
        "Legacy Founder",
        "2026-01-01T00:00:00+00:00",
    )
    assert store.get_identity("engineer@example.org") is None
    with legacy_db.begin() as db:
        db.exec_driver_sql("DELETE FROM identity")
    assert len(store.list_identities("legacy-org")) == 2


def test_activation_reports_only_counts_and_can_retry(legacy_db):
    migrate(legacy_db, "0002_directory")
    with legacy_db.begin() as db:
        db.exec_driver_sql(
            "INSERT INTO identity VALUES ('bad:private','secret','legacy-org','founder',NULL,'t'),"
            "('google:missing','secret','private-org','engineer',NULL,'t'),"
            "('google:badrole','secret','legacy-org','private-role',NULL,'t')"
        )
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with pytest.raises(SchemaMismatch) as error:
        activate_foundation(store)
    for count in ("unmappable=1", "missing_org=1", "unsupported_role=1"):
        assert count in str(error.value)
    assert "secret" not in str(error.value) and "private" not in str(error.value)
    with store.transaction() as db:
        assert foundation_phase(db) == "legacy"
        db.execute(text("DELETE FROM identity WHERE id <> 'google:legacy-founder'"))
    activate_foundation(store)
    assert len(store.list_identities("legacy-org")) == 1


def test_head_checks_include_users_tables(head_store):
    with head_store.engine.begin() as db:
        db.exec_driver_sql("DROP TABLE linked_identities")
    with pytest.raises(SchemaMismatch):
        require_head(head_store.engine)


@pytest.mark.parametrize("operation", ["create", "domain", "invite"])
def test_signup_rolls_back_on_identity_failure(head_store, operation, monkeypatch):
    from datetime import UTC, datetime

    store = head_store
    pending = PendingSignup("google:a", "a@example.org", hosted_domain="example.org")
    if operation != "create":
        store.create_org("one", "One")
        store.claim_domain("example.org", "one", verified=True)
        store.create_invite(
            "single", org_id="one", team_id="team", expires_at=datetime(2099, 1, 1, tzinfo=UTC)
        )
    before = store.org_footprint("one")

    def fail(*args, **kwargs):
        raise RuntimeError("identity failed")

    monkeypatch.setattr(store, "upsert_identity", fail)
    with pytest.raises(RuntimeError, match="identity failed"):
        if operation == "create":
            provision_org(store, pending, "One")
        elif operation == "domain":
            join_domain_org(store, pending, "one")
        else:
            redeem_invite_join(store, pending.email, pending.identity_id, "single", None)
    assert store.org_footprint("one") == before
    if operation == "invite":
        assert store.get_invite("single").uses_left == 1


def test_unknown_member_identifier_is_an_unsuccessful_promotion(head_store):
    head_store.create_org("one", "One")
    assert head_store.set_identity_role("google:", "one", "founder") is False


@pytest.mark.parametrize("reader", ["get", "list"])
def test_legacy_role_reads_after_demotion_in_same_transaction(legacy_db, reader):
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    with store.transaction() as db:
        founder = store.get_identity("google:legacy-founder", db=db)
        assert founder is not None and founder.role == "founder"
        assert store.set_identity_role(founder.id, founder.org_id, "engineer", db=db)
        if reader == "get":
            member = store.get_identity(founder.id, db=db)
        else:
            [member] = store.list_identities(founder.org_id, db=db)
        assert member is not None and member.role == "engineer"


def wait_for_lock_waiter(blocker, operation):
    from time import monotonic, sleep

    waiting = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )
    deadline = monotonic() + 5
    while not blocker.scalar(waiting):
        assert not operation.done(), "operation finished while the row was locked"
        assert monotonic() < deadline, "operation never waited for the lock"
        sleep(0.01)


@pytest.mark.parametrize("phase", ["legacy", "active"])
@pytest.mark.parametrize("change", ["delete", "reassign"])
def test_invite_join_waits_for_org_before_locking_invite(legacy_db, phase, change):
    from concurrent.futures import ThreadPoolExecutor

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    if phase == "active":
        activate_foundation(store)
    if change == "reassign":
        store.create_org("other", "Other")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with legacy_db.begin() as purging:
            purging.exec_driver_sql("SELECT id FROM org WHERE id='legacy-org' FOR UPDATE")
            join = pool.submit(
                redeem_invite_join, store, "new@example.org", "google:new", "legacy-invite", None
            )
            wait_for_lock_waiter(purging, join)
            # A purge holding this org must still be able to delete its invite immediately.
            purging.exec_driver_sql(
                "SELECT code FROM invite WHERE code='legacy-invite' FOR UPDATE NOWAIT"
            )
            if change == "delete":
                purging.exec_driver_sql("DELETE FROM invite WHERE code='legacy-invite'")
            else:
                purging.exec_driver_sql(
                    "UPDATE invite SET org_id='other' WHERE code='legacy-invite'"
                )
        assert join.result(timeout=5) is None
    assert store.get_identity("google:new") is None
    if change == "reassign":
        invite = store.get_invite("legacy-invite")
        assert invite is not None and invite.uses_left == 1


@pytest.mark.parametrize("phase", ["legacy", "active"])
def test_domain_proof_holds_tenant_through_join(legacy_db, phase):
    from manthana.server.signup import domain_org_for
    from sqlalchemy.exc import OperationalError

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    if phase == "active":
        activate_foundation(store)
    store.claim_domain("example.org", "legacy-org", verified=True)
    profile = PendingSignup("google:a", "a@example.org", hosted_domain="example.org")
    with store.transaction() as joining:
        assert domain_org_for(store, profile, db=joining) == "legacy-org"
        for query in (
            "SELECT id FROM org WHERE id='legacy-org' FOR UPDATE NOWAIT",
            "SELECT domain FROM org_domain WHERE domain='example.org' FOR NO KEY UPDATE NOWAIT",
        ):
            with pytest.raises(OperationalError, match="could not obtain lock"):
                with legacy_db.begin() as purging:
                    purging.exec_driver_sql(query)


def test_domain_claim_retries_when_purge_removes_the_winner(head_store):
    from sqlalchemy import event

    store = head_store
    if store.engine.dialect.name != "postgresql":
        pytest.skip("requires concurrent PostgreSQL writers")
    for org in ("original", "new"):
        store.create_org(org, org)
    assert store.claim_domain("example.org", "original") == "original"
    assert store.claim_domain("example.org", "new") == "original"

    with store.transaction() as claiming:
        @event.listens_for(claiming.connection(), "after_cursor_execute")
        def purge_after_conflict(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO org_domain") and cursor.rowcount == 0:
                with store.engine.begin() as purging:
                    purging.exec_driver_sql("SET LOCAL lock_timeout='2s'")
                    purging.exec_driver_sql("DELETE FROM org_domain WHERE org_id='original'")

        assert store.claim_domain("example.org", "new", db=claiming) == "new"
    assert store.get_org_by_domain("example.org") == "new"


def test_registration_during_final_account_purge(head_store):
    from concurrent.futures import ThreadPoolExecutor

    store = head_store
    if store.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locks")
    for org in ("old", "surviving"):
        store.create_org(org, org)
    store.upsert_identity("google:a", email="old@example.org", org_id="old", role="founder")
    old = store.get_identity("google:a", org_id="old")
    assert old is not None
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.engine.begin() as purging:
            # Hold the final account deletion uncommitted while the verified subject registers.
            purging.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": old.id})
            purging.exec_driver_sql("DELETE FROM org WHERE id='old'")
            registration = pool.submit(
                store.upsert_identity, "google:a", email="new@example.org",
                org_id="surviving", role="engineer",
            )
            wait_for_lock_waiter(purging, registration)
        registration.result(timeout=5)
    member = store.get_identity("google:a", org_id="surviving")
    assert member and member.id != old.id
    assert (member.email, member.role) == ("new@example.org", "engineer")


def test_users_backfill_bounds_database_locks_and_restores_timeouts(legacy_db):
    from manthana.server.migrations.runner import upgrade_connection
    from sqlalchemy import event

    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL transaction-local timeouts")
    migrate(legacy_db, "0002_directory")
    observed = []
    with legacy_db.begin() as db:
        db.exec_driver_sql("SET LOCAL statement_timeout='23s'")
        db.exec_driver_sql("SET LOCAL lock_timeout='17s'")

        @event.listens_for(db, "before_cursor_execute")
        def capture_timeouts(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("CREATE TABLE") and ".users " in statement:
                observed.append(
                    (
                        conn.exec_driver_sql("SHOW statement_timeout").scalar_one(),
                        conn.exec_driver_sql("SHOW lock_timeout").scalar_one(),
                    )
                )

        upgrade_connection(db, "0003_users")
        assert observed == [("5s", "5s")]
        assert db.exec_driver_sql("SHOW statement_timeout").scalar_one() == "23s"
        assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "17s"
