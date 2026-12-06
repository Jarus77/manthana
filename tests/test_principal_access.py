"""Project authority is evaluated at use, before reading or changing domain data.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, create_app
from manthana.server.auth import (
    issue_engineer_token,
    issue_founder_token,
    issue_team_token,
    issue_user_session,
)
from manthana.server.identity import provision_named_seat
from manthana.server.llm import ScriptedProvider
from manthana.server.migrations.runner import migrate
from manthana.server.permissions import require_project, resolve_principal
from manthana.server.storage import InMemoryObjectStore
from manthana.server.ui import COOKIE, promote_console_member, session_for
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

CONFIG = ServerConfig(jwt_secret="s" * 40, admin_token="operator-test-secret")
ACTIONS = {"wiki.read", "wiki.teach", "oversight.read", "members.manage", "mine.start",
           "room.read", "room.manage", "thread.write"}


def named(store, role="engineer", org="one", claimed_role=None, uid="human", expires_days=1):
    with store.transaction() as db:
        user = provision_named_seat(db, org, uid, role)
        return issue_user_session(CONFIG.jwt_secret, user_id=user.id, org_id=org,
                                  role=claimed_role or role, incarnation=user.incarnation,
                                  expires_days=expires_days)


def resolve(store, token):
    return resolve_principal(store, CONFIG, credential=token, ingress="console")


def test_project_action_matrix(head_store):
    store = head_store
    store.create_org("one", "One")
    engineer = {"wiki.read", "wiki.teach", "room.read", "thread.write"}
    cases = [
        (CONFIG.admin_token, "operator", None, set()),
        (issue_team_token(CONFIG.jwt_secret, org_id="one", team_id="r", actor="human"),
         "agent", None, set()),
        (issue_engineer_token(CONFIG.jwt_secret, org_id="one", actor="human"),
         "legacy", None, {"wiki.read"}),
        (issue_founder_token(CONFIG.jwt_secret, org_id="one"),
         "legacy", None, {"wiki.read", "oversight.read"}),
        (named(store, "engineer", claimed_role="founder", uid="eng"), "named", "eng", engineer),
        (named(store, "founder", uid="owner"), "named", "owner", ACTIONS),
    ]
    for credential, kind, uid, allowed in cases:
        p = resolve(store, credential)
        assert (p.kind, p.user_id) == (kind, uid)
        assert credential not in repr(p)
        if uid == "eng":
            assert p.role == "engineer"
        for action in ACTIONS:
            with store.transaction() as db:
                if action in allowed:
                    require_project(db, p, "one", action=action)
                else:
                    with pytest.raises(HTTPException) as denial:
                        require_project(db, p, "one", action=action)
                    assert denial.value.status_code == (
                        404 if kind != "named" and action.startswith(("thread.", "room.")) else 403
                    )


def test_authorization_reloads_role_and_active_project(head_store):
    store = head_store
    for org in ("one", "two"):
        store.create_org(org, org)
    token = named(store, "founder")
    named(store, "founder", org="two")
    p = resolve(store, token)
    with store.transaction() as db:
        with pytest.raises(HTTPException) as invisible:
            require_project(db, p, "two", action="thread.write")
        assert invisible.value.status_code == 404
        with pytest.raises(HTTPException) as wrong_org:
            require_project(db, p, "two", action="wiki.read")
        assert wrong_org.value.status_code == 403
    assert store.set_identity_role("human", "one", "engineer")
    with store.transaction() as db:
        with pytest.raises(HTTPException) as downgraded:
            require_project(db, p, "one", action="mine.start")
        assert downgraded.value.status_code == 403
        require_project(db, p, "one", action="wiki.read")
        db.execute(text("DELETE FROM project_memberships WHERE org_id='one'"))
    with store.transaction() as db, pytest.raises(HTTPException) as removed:
        require_project(db, p, "one", action="wiki.read")
    assert removed.value.status_code == 403
    with pytest.raises(HTTPException) as promotion:
        promote_console_member(CONFIG, store, token, "another-member", "one")
    assert promotion.value.status_code == 403
    with store.transaction() as db:
        denial = db.execute(text("SELECT org_id, user_id, outcome FROM project_audit")).one()
        assert tuple(denial) == ("one", "human", "deny")


def test_invalid_ambiguous_expired_and_revoked_credentials(head_store):
    store = head_store
    store.create_org("one", "One")
    token = named(store)
    prior = resolve(store, token)
    store.revoke_token(token)
    expired = issue_founder_token(CONFIG.jwt_secret, org_id="one", expires_days=-1)
    bad_signature = issue_founder_token("wrong" * 10, org_id="one")
    for credential in ("", token, expired, bad_signature, [CONFIG.admin_token, expired]):
        with pytest.raises(HTTPException) as invalid:
            resolve(store, credential)
        assert invalid.value.status_code == 401
    with store.transaction() as db, pytest.raises(HTTPException) as revoked:
        require_project(db, prior, "one", action="wiki.read")
    assert revoked.value.status_code == 401
    shared = issue_founder_token(CONFIG.jwt_secret, org_id="one")
    with pytest.raises(HTTPException) as ambiguous:
        resolve_principal(store, replace(CONFIG, admin_token=shared),
                          credential=shared, ingress="console")
    assert ambiguous.value.status_code == 401
    assert session_for(replace(CONFIG, admin_token=shared), shared, store) is None


@pytest.mark.parametrize("requested_org", ["one", "two"])
@pytest.mark.parametrize("denial", ["revoked", "expired"])
def test_denied_founder_promotion_audits_only_verified_project(head_store, requested_org, denial):
    store = head_store
    store.create_org("one", "One")
    store.create_org("two", "Two")
    token = named(store, "founder", expires_days=-1 if denial == "expired" else 1)
    if denial == "revoked":
        store.revoke_token(token)
    target = "google:target"
    store.upsert_identity(target, org_id="one", role="engineer", email="target@one.test")

    foreign_signature = issue_founder_token("another-secret" * 3, org_id="two")
    client = TestClient(create_app(CONFIG, store, InMemoryObjectStore(), ScriptedProvider([])))
    for credential in (foreign_signature, token):
        client.cookies.set(COOKIE, credential)
        response = client.post("/ui/api/console/members/promote",
                               json={"identity_id": target, "org_id": requested_org})
        assert response.status_code == 401

    member = store.get_identity(target, org_id="one")
    assert member and member.role == "engineer"
    with store.transaction() as db:
        row = db.execute(text(
            "SELECT org_id, user_id, kind, ingress, action, outcome, grant_ref FROM project_audit"
        )).one()
    assert tuple(row) == ("one", "human", "named", "console", "members.manage", "deny",
                          store.token_fingerprint(token))


def test_member_write_authorization_holds_membership_through_commit(head_store):
    head_store.create_org("one", "One")
    p = resolve(head_store, named(head_store, "founder"))
    with head_store.transaction() as db:
        require_project(db, p, "one", action="mine.start")
        with head_store.engine.begin() as other:
            other.exec_driver_sql("SET LOCAL lock_timeout='150ms'" if
                                  other.dialect.name == "postgresql" else "PRAGMA busy_timeout=150")
            with pytest.raises(OperationalError):
                other.exec_driver_sql("UPDATE project_memberships SET role='engineer'")
    assert head_store.set_identity_role("human", "one", "engineer")


@contextmanager
def fail_audit_insert(store, *, after=0):
    inserts = 0

    def audit_failure(conn, cursor, statement, parameters, context, executemany):
        nonlocal inserts
        if statement.lower().startswith("insert into project_audit"):
            inserts += 1
            if inserts > after:
                raise RuntimeError("audit unavailable")

    event.listen(store.engine, "before_cursor_execute", audit_failure)
    try:
        yield
    finally:
        event.remove(store.engine, "before_cursor_execute", audit_failure)


def test_operator_invite_and_audit_commit_together(head_store):
    store = head_store
    store.create_org("one", "One")
    client = TestClient(create_app(CONFIG, store, InMemoryObjectStore(), ScriptedProvider([])))
    url = "/v1/admin/invites"
    body = {"org_id": "one", "team_id": "core"}
    headers = {"X-Admin-Token": CONFIG.admin_token}
    with fail_audit_insert(store), pytest.raises(RuntimeError, match="audit unavailable"):
        client.post(url, headers=headers, json=body)
    assert store.list_invites("one") == []
    response = client.post(url, headers=headers, json=body)
    assert response.status_code == 200
    code = response.json()["code"]
    assert store.get_invite(code) is not None
    with store.transaction() as db:
        row = db.execute(text(
            "SELECT org_id, user_id, kind, ingress, action, outcome, grant_ref, resource "
            "FROM project_audit"
        )).one()
    assert tuple(row) == (
        "one", None, "operator", "admin", "members.manage", "allow",
        store.token_fingerprint(CONFIG.admin_token), sha256(code.encode()).hexdigest(),
    )


@pytest.mark.parametrize("requested_org", ["one", "two"])
def test_admin_invite_denial_uses_verified_project(head_store, requested_org):
    for org in ("one", "two"):
        head_store.create_org(org, org)
    token = issue_founder_token(CONFIG.jwt_secret, org_id="one")
    expired = issue_founder_token(CONFIG.jwt_secret, org_id="one", expires_days=-1)
    client = TestClient(create_app(CONFIG, head_store, InMemoryObjectStore(), ScriptedProvider([])))

    def invite(credential):
        return client.post("/v1/admin/invites", headers={"X-Admin-Token": credential},
                           json={"org_id": requested_org, "team_id": "core"})

    assert invite(token).status_code == 403
    head_store.revoke_token(token)
    assert invite(token).status_code == 401
    assert invite(expired).status_code == 401
    assert invite("invalid").status_code == 401
    assert not head_store.list_invites(requested_org)
    with head_store.transaction() as db:
        rows = db.execute(text(
            "SELECT org_id, kind, ingress, action, outcome, grant_ref FROM project_audit"
        )).all()
    assert sorted(tuple(row) for row in rows) == sorted(
        ("one", "legacy", "admin", "members.manage", "deny", head_store.token_fingerprint(grant))
        for grant in (token, token, expired)
    )


def test_operator_provisioning_and_maintenance_commit_with_audit(head_store):
    store = head_store
    client = TestClient(create_app(CONFIG, store, InMemoryObjectStore(), ScriptedProvider([])),
                        raise_server_exceptions=False)
    headers = {"X-Admin-Token": CONFIG.admin_token}
    token = issue_founder_token(CONFIG.jwt_secret, org_id="one")
    routes = [
        ("POST", "orgs", {"org_id": "one", "name": "One"}, lambda: store.get_org("one")),
        ("POST", "teams", {"org_id": "one", "team_id": "core", "name": "Core"},
         lambda: store.list_teams("one")),
        ("POST", "tokens", {"org_id": "one", "team_id": "core", "actor": "a"}, None),
        ("POST", "founder-tokens", {"org_id": "one"}, None),
        ("PUT", "orgs/one/privacy", {"mode": "open"}, lambda: store.get_org_privacy("one")),
        ("PUT", "orgs/one/quota", {"monthly_cap_usd": 1}, lambda: store.get_org_quota("one")),
        ("POST", "revoke-token", {"token": token}, lambda: store.is_token_revoked(token)),
    ]
    for method, path, body, changed in routes:
        url = f"/v1/admin/{path}"
        with fail_audit_insert(store):
            response = client.request(method, url, headers=headers, json=body)
        assert response.status_code == 500, path
        assert "token" not in response.text
        if changed:
            assert not changed(), path
        assert client.request(method, url, headers=headers, json=body).status_code == 200
        if changed:
            assert changed(), path
    with store.transaction() as db:
        rows = db.execute(text("SELECT * FROM project_audit")).mappings().all()
    assert len(rows) == len(routes)
    assert all((r["org_id"], r["kind"], r["user_id"], r["ingress"], r["outcome"], r["grant_ref"])
               == ("one", "operator", None, "admin", "allow",
                   store.token_fingerprint(CONFIG.admin_token)) for r in rows)
    assert CONFIG.admin_token not in repr(rows) and token not in repr(rows)


def test_each_operator_maintenance_write_requires_its_own_audit(head_store):
    from test_enrichment import _pending

    store = head_store
    store.create_org("one", "One")
    store.ingest_compaction(_pending(), org_id="one", team_id="core")
    client = TestClient(create_app(CONFIG, store, InMemoryObjectStore(), ScriptedProvider([])))
    url = "/v1/admin/enrichment/run?org_id=one"
    headers = {"X-Admin-Token": CONFIG.admin_token}
    with fail_audit_insert(store, after=1), pytest.raises(RuntimeError, match="audit unavailable"):
        client.post(url, headers=headers)
    assert store.get_enrichment_state("one", "c1") is None
    from test_worker_api import _pump_one

    pump = _pump_one(store, CONFIG)
    assert client.post(url, headers=headers).json()["waiting"] == 1
    pump.join(timeout=10)
    assert store.get_enrichment_state("one", "c1").state == "waiting"
    with store.transaction() as db:
        assert db.execute(text("SELECT count(*) FROM project_audit WHERE kind='operator' "
                               "AND org_id='one' AND outcome='allow'")).scalar_one() == 3


def test_operator_revoking_expired_grant_requires_audit(head_store):
    head_store.create_org("one", "One")
    token = issue_founder_token(CONFIG.jwt_secret, org_id="one", expires_days=-1)
    client = TestClient(create_app(CONFIG, head_store, InMemoryObjectStore(), ScriptedProvider([])))
    headers = {"X-Admin-Token": CONFIG.admin_token}
    with fail_audit_insert(head_store), pytest.raises(RuntimeError, match="audit unavailable"):
        client.post("/v1/admin/revoke-token", headers=headers, json={"token": token})
    assert not head_store.is_token_revoked(token)


def test_promotion_audit_is_atomic_and_denial_precedes_target_access(head_store, monkeypatch):
    store = head_store
    store.create_org("one", "One")
    token = named(store, "founder")
    store.upsert_identity("google:target", org_id="one", role="engineer", email="target@one.test")

    with fail_audit_insert(store), pytest.raises(RuntimeError, match="audit unavailable"):
        promote_console_member(CONFIG, store, token, "google:target", "one")
    assert store.get_identity("google:target", org_id="one").role == "engineer"
    promote_console_member(CONFIG, store, token, "google:target", "one")
    assert store.get_identity("google:target", org_id="one").role == "founder"
    assert store.set_identity_role("human", "one", "engineer")
    monkeypatch.setattr(store, "set_identity_role", lambda *a, **kw: pytest.fail("target touched"))
    with pytest.raises(HTTPException) as denied:
        promote_console_member(CONFIG, store, token, "secret target text", "one")
    assert denied.value.status_code == 403
    with store.transaction() as db:
        rows = db.execute(text("SELECT * FROM project_audit")).mappings().all()
    assert sorted(r["outcome"] for r in rows) == ["allow", "deny"]
    assert all(r["id"] and r["created_at"] and r["org_id"] == "one" for r in rows)
    assert all(r["user_id"] == "human" and r["kind"] == "named" and r["ingress"] == "console"
               and r["action"] == "members.manage" and r["grant_ref"] for r in rows)
    for secret in (token, "google:target", "secret target text"):
        assert secret not in repr(rows)


@pytest.mark.parametrize("previous", [None, "0004_credential_generations"])
def test_audit_revision_is_repeatable(db_engine, previous):
    if previous:
        migrate(db_engine, previous)
    for _ in range(2):
        assert migrate(db_engine, "0005_audit") == "0005_audit"
    with db_engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
            "0005_audit"
        )


def test_legacy_upgrade_defers_authority_until_activation(legacy_db):
    from manthana.server.directory import activate_foundation
    from manthana.server.store import ServerStore

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    shared = issue_founder_token(CONFIG.jwt_secret, org_id="legacy-org")
    p = resolve(store, shared)
    with store.transaction() as db:
        require_project(db, p, "legacy-org", action="members.manage")
        with pytest.raises(HTTPException) as hidden:
            require_project(db, p, "legacy-org", action="thread.write")
        assert hidden.value.status_code == 404
    target = "google:legacy-engineer"
    store.upsert_identity(target, org_id="legacy-org", role="engineer", email="eng@example.org")
    before = store.get_identity(target, org_id="legacy-org")
    assert before and before.role == "engineer"
    promote_console_member(CONFIG, store, shared, target)
    after = store.get_identity(target, org_id="legacy-org")
    assert after and after.role == "founder"
    with store.transaction() as db:
        assert not db.execute(text("SELECT id FROM project_audit")).all()
    activate_foundation(store)
    with store.transaction() as db, pytest.raises(HTTPException) as denied:
        require_project(db, p, "legacy-org", action="members.manage")
    assert denied.value.status_code == 403
