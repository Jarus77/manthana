"""Tenant deletion — removing an org completely, without touching anyone else.

The load-bearing properties, in order of how badly each would hurt:

  1. Deleting org A leaves org B *bit-identical*. This is the one that matters —
     a delete that reached across tenants would be the worst bug the product
     could have.
  2. Nothing of the deleted org survives, in any table, including tables added to
     the schema after this code was written.
  3. Dry run by default, and it really writes nothing.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import typer
import typer.main
from fastapi.testclient import TestClient
from manthana.schemas import EngineeringCompaction, Outcome, Surface
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.cli import app as server_cli
from manthana.server.llm import ScriptedProvider
from manthana.server.purge import delete_org
from manthana.server.storage import InMemoryObjectStore
from manthana.server.store import _DELETE_ORG_KEEP
from manthana.server.tables import SERVER_TABLES

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
ADMIN = {"X-Admin-Token": "adm"}


def _comp(cid: str, actor: str = "e@x.com") -> EngineeringCompaction:
    return EngineeringCompaction(
        id=cid,
        session_id=cid,
        actor=actor,
        surface=Surface.claude_code,
        project="demo",
        started_at=_T0,
        ended_at=_T0,
        duration_seconds=1.0,
        task_intent=f"intent {cid}",
        approach="a",
        outcome=Outcome.success,
        est_cost_usd=0.5,
        tier_used="opus",
        released=True,
    )


def _make():
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    store = ServerStore.open("sqlite://")
    obj = InMemoryObjectStore()
    client = TestClient(create_app(config, store, obj, ScriptedProvider([])))
    return client, store, obj


def _data_footprint(store: ServerStore, org: str) -> dict[str, int]:
    """The org's footprint minus its audit trail.

    ``purge_audit`` is deliberately excluded from these comparisons: every delete
    and every dry run appends a row there, so a raw footprint comparison would be
    asserting that auditing does not happen. The audit is asserted on its own,
    where it is the subject rather than noise.
    """
    return {k: v for k, v in store.org_footprint(org).items() if k != "purge_audit"}


def _populate(store: ServerStore, obj: InMemoryObjectStore, org: str, *, n: int = 3) -> None:
    """Give an org a body across as many tables as a real tenant touches."""
    store.create_org(org, org.title())
    store.create_team(f"{org}-core", org, "core")
    store.upsert_actor(f"e@{org}.com", org, f"{org}-core")
    store.upsert_identity(
        f"google:{org}", email=f"e@{org}.com", org_id=org, role="founder"
    )
    store.claim_domain(f"{org}.com", org)
    store.create_invite(
        f"code-{org}", org_id=org, team_id=f"{org}-core", uses=5,
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    store.set_org_quota(org, 42.0)
    store.set_org_privacy(org, "open")
    for i in range(n):
        cid = f"{org}-c{i}"
        store.ingest_compaction(_comp(cid, f"e@{org}.com"), org_id=org, team_id=f"{org}-core")
        key = f"raw/{org}/{cid}.jsonl"
        obj.put(key, b'{"turns": []}')
        store.record_raw(cid, org_id=org, object_key=key)


# ── the property that matters most ─────────────────────────────────────────
def test_deleting_one_org_leaves_the_other_bit_identical() -> None:
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    _populate(store, obj, "beta")
    before = store.org_footprint("beta")

    delete_org(store, obj, org_id="alpha", confirm=True)

    assert store.org_footprint("beta") == before
    assert store.get_org("beta") is not None
    assert store.get_identity("google:beta") is not None
    assert store.get_org_by_domain("beta.com") == "beta"
    assert store.get_org_quota("beta") == 42.0
    assert store.count_compactions("beta") == 3


def test_nothing_of_the_deleted_org_survives() -> None:
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    assert store.org_footprint("alpha")  # precondition: there was something there

    delete_org(store, obj, org_id="alpha", confirm=True)

    # Everything is gone except the audit row recording that it went — which is
    # written after the sweep precisely so it survives it.
    assert _data_footprint(store, "alpha") == {}
    assert store.org_footprint("alpha") == {"purge_audit": 1}
    assert store.get_org("alpha") is None
    assert store.get_identity("google:alpha") is None
    # The domain claim must go too, or a later signup from that domain is offered
    # a join into an org that no longer exists.
    assert store.get_org_by_domain("alpha.com") is None
    assert store.get_invite("code-alpha") is None
    assert store.count_compactions("alpha") == 0


def test_raw_blobs_go_with_the_rows() -> None:
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    keys = store.raw_object_keys("alpha")
    assert keys and all(obj.get(k) is not None for k in keys)

    report = delete_org(store, obj, org_id="alpha", confirm=True)

    assert report.blobs_deleted == len(keys)
    assert all(obj.get(k) is None for k in keys)


def test_a_blob_failure_deletes_nothing_at_all() -> None:
    """Ordering contract, same as purge: blobs first, and a failure must leave the
    DB completely intact so the whole operation can simply be re-run. Committing
    the rows first would strip the only pointers to those blobs forever."""
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    before = _data_footprint(store, "alpha")

    class RefusingStore(InMemoryObjectStore):
        def delete(self, key: str) -> bool:
            return False

    report = delete_org(store, RefusingStore(), org_id="alpha", confirm=True)

    assert report.error and "nothing deleted" in report.error
    assert _data_footprint(store, "alpha") == before
    # The failed attempt is on the record, with its reason.
    audit = store.list_purge_audit("alpha")
    assert audit and audit[0].deleted == 0 and audit[0].data["error"] == report.error


# ── the guard that keeps this correct as the schema grows ──────────────────
#: Tables that carry no ``org_id`` column and so cannot be swept by matching on
#: one. The org row is removed by primary key. The phase belongs to the installation.
#: Anything landing here in future needs a deliberate decision, which is what the
#: test below forces.
_NOT_ORG_SCOPED = frozenset({"org", "project_id_registry", "foundation_state", "users",
                             "linked_identities"})


def test_every_table_is_swept_excused_or_known_unscoped() -> None:
    """The drift guard.

    A hand-written table list goes stale the moment someone adds a table, and the
    failure mode is a deleted tenant's data quietly surviving its own deletion.

    Note what this deliberately does NOT assert: that every table with an
    ``org_id`` is swept. ``org_scoped_tables()`` is *defined* as "has org_id,
    minus the excused set", so that comparison is true by construction and could
    never fail. The real gap is a new table that holds tenant data under some
    other key — it would have no ``org_id``, so the sweep would silently skip it
    and nothing else would notice. That is what this catches.
    """
    _, store, _ = _make()
    swept = {t.__tablename__ for t in store.org_scoped_tables()}
    accounted = swept | set(_DELETE_ORG_KEEP) | _NOT_ORG_SCOPED
    unaccounted = {str(t.__tablename__) for t in SERVER_TABLES} - accounted
    assert not unaccounted, (
        f"table(s) {sorted(unaccounted)} carry no org_id, so delete_org cannot "
        "sweep them. If they hold tenant data, delete_org needs to handle them "
        "explicitly; if not, add them to _NOT_ORG_SCOPED."
    )


def test_the_revocation_blocklist_survives_deletion() -> None:
    """Dropping a blocklist entry can only ever RE-ENABLE a credential, which is
    the wrong direction for a security control. The rows are hashes, not tenant
    data, so they cost nothing to keep."""
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    store.revoke_token("a-leaked-jwt", reason="test", revoked_by="admin", org_id="alpha")
    assert store.is_token_revoked("a-leaked-jwt")

    delete_org(store, obj, org_id="alpha", confirm=True)

    assert store.is_token_revoked("a-leaked-jwt")


# ── dry run ────────────────────────────────────────────────────────────────
def test_dry_run_counts_without_deleting() -> None:
    _, store, obj = _make()
    _populate(store, obj, "alpha")
    before = _data_footprint(store, "alpha")

    report = delete_org(store, obj, org_id="alpha")

    assert report.dry_run is True
    assert report.counts == before
    assert report.total() == sum(before.values())
    assert _data_footprint(store, "alpha") == before  # nothing moved
    assert store.raw_object_keys("alpha")  # blobs untouched too


def test_dry_run_is_audited() -> None:
    """Knowing someone previewed deleting a customer is itself of governance
    interest, and it ties a later confirmed delete back to its preview."""
    _, store, obj = _make()
    _populate(store, obj, "alpha")

    report = delete_org(store, obj, org_id="alpha")

    audit = store.list_purge_audit("alpha")
    assert report.audit_id is not None
    assert [a.id for a in audit] == [report.audit_id]
    assert audit[0].dry_run is True and audit[0].deleted == 0


def test_the_delete_audit_survives_the_delete_that_wrote_it() -> None:
    """purge_audit carries org_id, so it is swept by delete_org too — the audit row
    is therefore written AFTER the sweep, or the operation would erase its own
    record."""
    _, store, obj = _make()
    _populate(store, obj, "alpha")

    report = delete_org(store, obj, org_id="alpha", confirm=True)

    audit = store.list_purge_audit("alpha")
    assert [a.id for a in audit] == [report.audit_id]
    assert audit[0].dry_run is False and audit[0].deleted > 0


def test_delete_rolls_back_when_final_audit_fails(head_store, monkeypatch):
    head_store.create_org("one", "One")

    def fail_after_sweep(**kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(head_store, "record_purge_audit", fail_after_sweep)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        delete_org(head_store, InMemoryObjectStore(), org_id="one", confirm=True)
    assert head_store.get_org("one") is not None
    assert not head_store.is_project_retired("one")


def test_unknown_org_is_a_404_not_a_silent_success() -> None:
    client, store, _ = _make()
    resp = client.post(
        "/v1/admin/delete-org", json={"org_id": "ghost", "confirm": True}, headers=ADMIN
    )
    assert resp.status_code == 404
    assert "ghost" in resp.json()["detail"]


# ── the HTTP surface ───────────────────────────────────────────────────────
def test_endpoint_requires_admin() -> None:
    client, store, obj = _make()
    _populate(store, obj, "alpha")

    resp = client.post("/v1/admin/delete-org", json={"org_id": "alpha", "confirm": True})

    assert resp.status_code == 401
    assert store.get_org("alpha") is not None


def test_endpoint_defaults_to_a_dry_run() -> None:
    client, store, obj = _make()
    _populate(store, obj, "alpha")

    resp = client.post("/v1/admin/delete-org", json={"org_id": "alpha"}, headers=ADMIN)

    body = resp.json()
    assert body["dry_run"] is True and body["total"] > 0
    assert store.get_org("alpha") is not None


def test_endpoint_deletes_on_confirm() -> None:
    client, store, obj = _make()
    _populate(store, obj, "alpha")
    _populate(store, obj, "beta")

    body = client.post(
        "/v1/admin/delete-org", json={"org_id": "alpha", "confirm": True}, headers=ADMIN
    ).json()

    assert body["dry_run"] is False and body["total"] > 0
    assert body["counts"]["org"] == 1
    assert store.get_org("alpha") is None
    assert store.get_org("beta") is not None
    receipt, = store.list_purge_audit("alpha")
    assert receipt.id == body["audit_id"]
    assert receipt.data["kind"] == "operator" and receipt.data["ingress"] == "admin"
    assert receipt.data["grant_ref"] == store.token_fingerprint(ADMIN["X-Admin-Token"])


# ── the CLI contract ───────────────────────────────────────────────────────
def test_cli_requires_an_explicit_confirm_flag() -> None:
    """The safety is the flag, so assert it exists on the real Click command
    rather than trusting help text that rich re-wraps per terminal width."""
    group = typer.main.get_command(server_cli)
    cmd = group.commands["delete-org"]  # type: ignore[attr-defined]
    opts = {opt for param in cmd.params for opt in param.opts}
    assert "--confirm" in opts
    confirm = next(p for p in cmd.params if "--confirm" in p.opts)
    assert confirm.default is False  # dry run unless asked otherwise


def test_old_writer_can_purge_but_cannot_reassign_retired_id(legacy_db):
    from manthana.server.directory import activate_foundation
    from manthana.server.migrations.runner import migrate
    from sqlalchemy.exc import IntegrityError

    migrate(legacy_db)
    with legacy_db.begin() as db:
        db.exec_driver_sql("UPDATE team SET name='Late label'")
        db.exec_driver_sql("UPDATE actor SET team_id='implicit'")
        for table in ("team", "actor", "identity", "invite", "released_compaction"):
            db.exec_driver_sql(f"DELETE FROM {table} WHERE org_id='legacy-org'")
        db.exec_driver_sql("DELETE FROM org WHERE id='legacy-org'")
    with pytest.raises(IntegrityError), legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO org VALUES ('legacy-org', 'Recreated', 'now')")
    with legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO org VALUES ('replacement', 'Recreated', 'now')")
    store = ServerStore(legacy_db)
    activate_foundation(store)
    assert store.org_footprint("legacy-org") == {}
    assert store.org_footprint("replacement") == {"org": 1}


def test_legacy_purge_sweeps_journal_without_reporting_it(legacy_db):
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    store.create_team("legacy-team", "legacy-org", "Updated")
    before = store.org_footprint("legacy-org")
    assert "directory_journal" not in before
    report = delete_org(store, InMemoryObjectStore(), org_id="legacy-org", confirm=True)
    assert report.counts == before
    assert store.list_purge_audit("legacy-org")[0].deleted == sum(before.values())
    with legacy_db.connect() as db:
        assert db.exec_driver_sql("SELECT count(*) FROM directory_journal").scalar_one() == 0


def test_directory_writes_reject_unknown_or_deleted_org(head_store):
    from manthana.server.auth import issue_team_token

    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), ScriptedProvider([])))
    team = {"org_id": "ghost", "team_id": "core"}
    for path, body in (("teams", {**team, "name": "Core"}), ("invites", team)):
        response = client.post(f"/v1/admin/{path}", json=body, headers=ADMIN)
        assert response.status_code == 404
    head_store.create_org("ghost", "Ghost")
    token = issue_team_token(config.jwt_secret, org_id="ghost", team_id="core", actor="sam")
    head_store.delete_org("ghost")
    response = client.post(
        "/v1/compactions", headers={"Authorization": f"Bearer {token}"},
        json={"compactions": [_comp("late").model_dump(mode="json")]},
    )
    assert response.status_code == 401
    assert head_store.org_footprint("ghost") == {}


def test_project_delete_counts_only_final_accounts_and_bindings(head_store):
    from manthana.server.identity import IdentityKey, attach_identity, find_user

    store = head_store
    for org in ("first", "last"):
        store.create_org(org, org)
        store.upsert_identity("google:person", email="a@b", org_id=org, role="engineer")
    key = IdentityKey("google", "https://accounts.google.com", "person")
    with store.transaction() as db:
        uid = find_user(db, key)
        assert uid
        attach_identity(db, uid, IdentityKey("slack", "team", "person"))
    for org in ("first", "last"):
        before = store.org_footprint(org)
        assert before["project_memberships"] == 1
        assert before.get("users", 0) == (org == "last")
        assert before.get("linked_identities", 0) == (2 if org == "last" else 0)
        assert store.delete_org(org) == before
        assert store.org_footprint(org) == {}
        with store.transaction() as db:
            assert find_user(db, key) == (uid if org == "first" else None)


def test_purging_stale_shadow_keeps_moved_subject_uid(legacy_db):
    from manthana.server.directory import activate_foundation
    from manthana.server.identity import IdentityKey, find_user
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    key = IdentityKey("google", "https://accounts.google.com", "legacy-founder")
    with store.transaction() as db:
        uid = find_user(db, key)
        assert uid
    with legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO org VALUES ('other','Other','now')")
        db.exec_driver_sql("UPDATE identity SET org_id='other'")
    before = store.org_footprint("legacy-org")
    assert "users" not in before and "linked_identities" not in before
    assert store.delete_org("legacy-org") == before
    activate_foundation(store)
    with store.transaction() as db:
        assert find_user(db, key) == uid
    member = store.get_identity("google:legacy-founder", org_id="other")
    assert member and member.role == "founder"


def test_legacy_purge_of_returning_subject_removes_unscoped_personal_data(legacy_db):
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    with legacy_db.begin() as db:
        # v0.7.9 sweeps its own tables. The org FK cascades only the shadow membership.
        for table in ("team", "actor", "identity", "invite", "released_compaction"):
            db.exec_driver_sql(f"DELETE FROM {table} WHERE org_id='legacy-org'")
        db.exec_driver_sql("DELETE FROM org WHERE id='legacy-org'")
        assert db.exec_driver_sql("SELECT count(*) FROM project_memberships").scalar_one() == 0
    store = ServerStore(legacy_db)
    store.create_org("second", "Second")
    store.upsert_identity(
        "google:legacy-founder", email="renamed@example.org", org_id="second", role="founder"
    )
    before = store.org_footprint("second")
    assert before == {"org": 1, "identity": 1, "linked_identities": 1, "users": 1}
    assert store.delete_org("second") == before
    with legacy_db.connect() as db:
        for table in ("users", "linked_identities"):
            assert db.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0


def test_legacy_purge_of_current_owner_counts_and_removes_stale_membership(legacy_db):
    from manthana.server.migrations.runner import migrate

    with legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO org VALUES ('other','Other','now')")
        db.exec_driver_sql(
            "INSERT INTO identity VALUES ('google:local','local@example.org',"
            "'other','engineer',NULL,'now')"
        )
    migrate(legacy_db)
    with legacy_db.begin() as db:
        db.exec_driver_sql("UPDATE identity SET org_id='other' WHERE id='google:legacy-founder'")

    store = ServerStore(legacy_db)
    # One shadow membership is in the target org and one still points at the original org.
    expected = {
        "org": 1, "identity": 2, "project_memberships": 2, "users": 2, "linked_identities": 2
    }
    assert store.org_footprint("other") == expected
    assert store.delete_org("other") == expected
    assert store.get_org("legacy-org") is not None
    with legacy_db.connect() as db:
        for table in ("identity", "users", "linked_identities", "project_memberships"):
            assert db.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0


def test_project_action_audit_is_counted_and_swept_with_its_org(head_store):
    from manthana.server.permissions import record_audit, resolve_principal

    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    p = resolve_principal(head_store, config, credential="adm", ingress="operator")
    for org in ("first", "second"):
        head_store.create_org(org, org)
        with head_store.transaction() as db:
            record_audit(db, p, org_id=org, action="members.manage",
                         resource="project", outcome="deny")
    assert head_store.delete_org("first")["project_audit"] == 1
    assert head_store.org_footprint("first") == {}
    assert head_store.org_footprint("second")["project_audit"] == 1


def test_queue_rows_and_receipts_are_counted_and_purged(head_store):
    from manthana.server.jobs import open_queue

    queue = open_queue(head_store.engine)
    head_store.create_org("org", "Org")
    job = queue.schedule_due("org", "scheduled", 30, {"customer": "data"})
    lease = queue.claim("worker")
    assert lease and lease.id == job
    with head_store.transaction() as db:
        assert queue.record_receipt(db, lease, "item")
    system = queue.enqueue(None, "tick", "key", {})
    counts = {"org": 1, "jobs": 1, "job_receipts": 1, "schedule_cursors": 1}
    assert head_store.org_footprint("org") == counts
    assert head_store.delete_org("org") == counts
    assert queue.get(lease.id) is None and queue.get(system) is not None
    assert not queue.finish(lease, {})


def test_rooms_threads_and_grants_are_counted_and_purged(head_store):
    from auth_helpers import named_member_token
    from manthana.server.collaboration import create_thread, set_room_member
    from manthana.server.events import append_derived_event, append_event
    from manthana.server.permissions import resolve_principal
    from sqlalchemy import text

    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    for org in ("first", "second"):
        head_store.create_org(org, org)
        head_store.create_team("core", org, "Core")
        founder = resolve_principal(head_store, config, ingress="console", credential=(
            named_member_token(head_store, config.jwt_secret, org, f"owner-{org}", "founder")))
        named_member_token(head_store, config.jwt_secret, org, "shared-person", "engineer")
        with head_store.transaction() as db:
            for uid in (f"owner-{org}", "shared-person"):
                set_room_member(db, founder, org, "core", uid, True)
        head_store.ingest_compaction(_comp(f"{org}-c"), org_id=org, team_id="core")
        with head_store.transaction() as db:
            thread = create_thread(db, founder, org, "core", title="Plan", visibility="shared")
            append_event(db, founder, org, "core", thread, request_id="q", text="what?")
            append_derived_event(db, founder, org, "core", thread, request_id="a", text="this",
                                 evidence=[f"{org}-c"])
    before = head_store.org_footprint("first")
    assert before["room_memberships"] == 2 and before["threads"] == 1
    assert before["thread_events"] == 2 and before["event_sources"] == 1
    assert head_store.delete_org("first") == before
    assert head_store.org_footprint("first") == {}
    after = head_store.org_footprint("second")
    assert after["room_memberships"] == 2 and after["threads"] == 1
    assert after["thread_events"] == 2 and after["event_sources"] == 1
    with head_store.transaction() as db:
        assert db.execute(text("SELECT count(*) FROM users WHERE id='shared-person'")).scalar() == 1
