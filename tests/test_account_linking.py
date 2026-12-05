"""Explicit provider linking, founder enrollment and offline named seats."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, cli, create_app, signin
from manthana.server.auth import issue_founder_token, issue_user_session, verify_user_session
from manthana.server.identity import GOOGLE_ISSUER, IdentityKey, find_user
from manthana.server.llm import ScriptedProvider
from manthana.server.migrations.runner import migrate
from manthana.server.purge import delete_org
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import AuthStateRow, UserRow
from manthana.server.ui import COOKIE, session_for
from sqlmodel import Session
from test_provider_signin import API, PROJECTS, SECRET, browser, claims, invitation, login
from typer.testing import CliRunner

ORIGIN = "https://example.org"
EMAIL = "person@example.org"


def link(client, provider, origin=ORIGIN):
    return client.post(f"/ui/api/identities/{provider}/link", json={},
                       headers={"Origin": origin})


def begin(client, provider="google"):
    response = link(client, provider)
    assert response.status_code == 200, response.text
    query = parse_qs(urlsplit(response.json()["url"]).query)
    assert query["nonce"]
    return query["state"][0]


def finish(client, state, subject="G", provider="google"):
    return client.get(f"/ui/auth/{provider}/callback", params={
        "code": subject + "|" + EMAIL, "state": state,
    })


def founder(client, org="one"):
    token = issue_founder_token(SECRET, org_id=org)
    token_login(client, token)
    return token


def token_login(client, token):
    response = client.post("/ui/api/wiki/login", json={"token": token})
    assert response.status_code == 200


def approve(monkeypatch, subject="G", org="one"):
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", SECRET)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "admin")
    return CliRunner().invoke(cli.app, [
        "approve-founder", "--org", org, "--provider", "google",
        "--issuer", GOOGLE_ISSUER, "--subject", subject,
    ])


def test_named_link_requires_two_fresh_proofs_and_preserves_project(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "S", EMAIL) == "/signup/choose"
    assert client.post(API + "/create", json={"org_name": "One"}).status_code == 200
    head_store.create_org("alpha", "Alpha")
    invitation(head_store, "alpha")
    assert login(client, "S", EMAIL, invite="alpha") == "/ui/home"
    assert [p["org_id"] for p in client.get(PROJECTS).json()["items"]] == ["alpha", "one"]
    assert client.post(PROJECTS + "/one/select", json={}).status_code == 200
    original = claims(client)
    assert link(client, "google", "https://elsewhere.test").status_code == 403
    state = begin(client)
    assert finish(client, state, provider="slack").headers.get("location") != "/ui"
    copied = TestClient(client.app, follow_redirects=False)
    assert finish(copied, state).headers.get("location") != "/ui"
    assert finish(client, state).headers["location"] == "/ui"
    assert claims(client)["uid"] == original["uid"] and claims(client)["org"] == "one"
    assert claims(client)["exp"] <= original["exp"]
    assert login(copied, "G", EMAIL, provider="google") == "/ui/home"
    assert claims(copied)["org"] == "alpha"
    assert claims(copied)["uid"] == original["uid"]

    separate = TestClient(client.app, follow_redirects=False)
    assert login(separate, "other", EMAIL, provider="google") == "/signup/choose"
    assert separate.post(API + "/create", json={"org_name": "Other"}).status_code == 200
    assert claims(separate)["uid"] != original["uid"]
    assert finish(separate, begin(separate, "slack"), "S", "slack").status_code == 409
    assert login(separate, "S", EMAIL) == "/ui/home"
    assert claims(separate)["uid"] == original["uid"]


@pytest.mark.parametrize(("configured", "origin", "status"), [
    ("https://EXAMPLE.org:443", "https://example.org", 200),
    ("https://example.org:8443", "https://example.org:8443", 200),
    ("https://example.org:8443", "https://example.org", 403),
])
def test_link_uses_canonical_public_origin(head_store, configured, origin, status):
    config = ServerConfig(jwt_secret=SECRET, admin_token="admin", public_url=configured,
                          google_client_id="g", google_client_secret="g",
                          enable_self_serve_signup=True)
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), ScriptedProvider([])))
    head_store.create_org("one", "One")
    founder(client)
    assert link(client, "google", origin).status_code == status


def test_token_login_cannot_supply_provider_freshness(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "S", EMAIL) == "/signup/choose"
    assert client.post(API + "/create", json={"org_name": "One"}).status_code == 200
    uid = claims(client)["uid"]
    state = begin(client)
    token = issue_user_session(SECRET, user_id=uid, org_id="one", role="founder", expires_days=1)
    token_login(client, token)
    assert link(client, "google").status_code == 401
    assert finish(client, state).headers.get("location") != "/ui"
    with head_store.transaction() as db:
        assert find_user(db, IdentityKey("google", GOOGLE_ISSUER, "G")) is None


def test_legacy_pending_approval_and_single_credential_binding(head_store, monkeypatch):
    client, config = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    token = founder(client)
    pending = finish(client, begin(client))
    assert pending.status_code == 200
    assert GOOGLE_ISSUER in pending.text and "G" in pending.text and "google" in pending.text
    assert token not in pending.text and client.cookies[COOKIE] == token
    assert approve(monkeypatch, "other").exit_code != 0
    result = approve(monkeypatch)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() in pending.text  # nonsecret claim ID
    assert client.cookies[COOKIE] == token
    assert finish(client, begin(client)).headers["location"] == "/ui"
    member = verify_user_session(SECRET, client.cookies[COOKIE])
    assert (member.org_id, member.role) == ("one", "founder")
    old = session_for(config, token, head_store)
    assert old and old.user_id is None
    token_login(client, token)
    assert link(client, "google").status_code == 409
    assert approve(monkeypatch).exit_code != 0


def test_old_founder_cannot_read_same_name_replacement(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    token = founder(client)
    expiry = claims(client)["exp"]
    assert finish(client, begin(client)).status_code == 200
    assert approve(monkeypatch).exit_code == 0
    assert finish(client, begin(client)).headers["location"] == "/ui"

    assert head_store.delete_org("one")["org"] == 1
    replacement = TestClient(client.app, follow_redirects=False)
    assert login(replacement, "replacement", EMAIL) == "/signup/choose"
    assert replacement.post(API + "/create", json={"org_name": "One"}).status_code == 200
    assert claims(replacement)["org"] == "one-2"
    assert client.post("/v1/admin/orgs", headers={"X-Admin-Token": "admin"},
                       json={"org_id": "one", "name": "Recreated"}).status_code == 409

    client.cookies.clear()
    client.cookies.set(COOKIE, token)
    assert client.get("/ui/api/console/members").status_code == 401
    assert client.get("/v1/founder/topics", params={"org_id": "one"},
                      headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post("/ui/api/wiki/login", json={"token": token}).status_code == 401
    assert link(client, "google").status_code == 401
    with head_store.transaction() as db:
        fingerprint = head_store.token_fingerprint(token)
        receipt = db.get_one(AuthStateRow, "founder:" + fingerprint)
        assert receipt.org_id is None and receipt.details == {}
        assert receipt.consumed and receipt.expires_at == expiry


def test_upgrade_denies_old_founder_after_audited_id_reuse(db_engine, monkeypatch):
    migrate(db_engine, "0004_founder_receipts")
    store = ServerStore(db_engine)
    store.create_org("one", "Original")
    store.create_org("two", "Survivor")
    token = issue_founder_token(SECRET, org_id="one")
    survivor_token = issue_founder_token(SECRET, org_id="two")
    delete_org(store, InMemoryObjectStore(), org_id="one", confirm=True)
    delete_org(store, InMemoryObjectStore(), org_id="two", confirm=False)
    store.create_org("one", "Replacement")
    migrate(db_engine)

    client, _ = browser(store, monkeypatch)
    client.cookies.set(COOKIE, token)
    assert client.get("/ui/api/console/members").status_code == 401
    assert client.get("/v1/founder/topics", params={"org_id": "one"},
                      headers={"Authorization": f"Bearer {token}"}).status_code == 401
    client.cookies.clear()
    token_login(client, survivor_token)
    assert client.get("/ui/api/console/members").status_code == 200


def test_upgrade_detaches_existing_spent_receipts(db_engine):
    migrate(db_engine, "0004_domain_proof")
    store = ServerStore(db_engine)
    store.create_org("old", "Old")
    with store.transaction() as db:
        db.add(AuthStateRow(id="founder:hash", binding="hash", expires_at=2000000000,
                            consumed=True, details={"uid": "person"}, org_id="old"))
        db.add(AuthStateRow(id="request", binding="key", expires_at=2000000000,
                            consumed=False, details={"fingerprint": "other"}, org_id="old"))
    migrate(db_engine)
    assert store.delete_org("old")["auth_state"] == 1
    with Session(db_engine) as db:
        receipt = db.get_one(AuthStateRow, "founder:hash")
        assert receipt.org_id is None and receipt.details == {} and receipt.consumed
        assert receipt.expires_at == 2000000000 and receipt.binding == "hash"
        assert db.get(AuthStateRow, "request") is None


@pytest.mark.parametrize("change", ["revoked", "different-token", "lost-cookie"])
def test_original_credential_rechecked_after_target_proof(head_store, monkeypatch, change):
    client, _ = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    token = founder(client)
    state = begin(client)
    if change == "revoked":
        exchange = signin.exchange_profile

        def revoke_during_exchange(*args):
            head_store.revoke_token(token)
            return exchange(*args)

        monkeypatch.setattr(signin, "exchange_profile", revoke_during_exchange)
    elif change == "different-token":
        token_login(client, issue_founder_token(SECRET, org_id="one", expires_days=2))
    else:
        client.cookies.delete(COOKIE)
    response = finish(client, state)
    assert response.status_code >= 400 or "error=" in response.headers.get("location", "")
    assert approve(monkeypatch).exit_code != 0


def test_existing_founder_entitlement_and_concurrent_claim(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "G", EMAIL, provider="google") == "/signup/choose"
    assert client.post(API + "/create", json={"org_name": "One"}).status_code == 200
    uid = claims(client)["uid"]
    token = founder(client)
    other = TestClient(client.app, follow_redirects=False)
    token_login(other, token)
    attempts = [(c, begin(c)) for c in (client, other)]
    gate = Barrier(2, timeout=5)

    def attempt(pair):
        c, state = pair
        gate.wait()
        return finish(c, state).headers.get("location") == "/ui"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, attempts, timeout=15))
    assert sorted(results) == [False, True]
    assert claims(attempts[results.index(True)][0])["uid"] == uid


def test_offline_named_seat(head_store, tmp_path, monkeypatch):
    client, _ = browser(head_store, monkeypatch, google=False)
    head_store.create_org("one", "One")
    (tmp_path / "server-secrets.toml").write_text(
        f'[secrets]\njwt_secret="{SECRET}"\nadmin_token="operator"\n'
    )
    for name in ("JWT_SECRET", "ADMIN_TOKEN"):
        monkeypatch.delenv("MANTHANA_SERVER_" + name, raising=False)

    offline = TestClient(create_app(ServerConfig(jwt_secret=SECRET, admin_token="operator"),
                                    head_store, InMemoryObjectStore(), ScriptedProvider([])))
    def issue(org, role, uid="person-17"):
        return CliRunner().invoke(cli.app, [
            "user-token", "--org", org, "--user-id", uid, "--role", role,
            "--data", str(tmp_path),
        ])

    assert issue("unknown", "founder").exit_code != 0
    assert issue("one", "admin").exit_code != 0
    assert issue("one", "engineer", "google:subject").exit_code != 0
    with head_store.transaction() as db:
        assert db.get(UserRow, "google:subject") is None
    for _ in range(2):
        result = issue("one", "engineer")
        assert result.exit_code == 0, result.output
        token_login(offline, result.stdout.strip())
        assert offline.get("/ui/api/wiki/me").json()["author"] == "person-17"
        token_login(client, result.stdout.strip())
        assert client.get("/ui/api/wiki/me").json()["author"] == "person-17"
        assert claims(client)["role"] == "engineer"
    assert link(client, "slack").status_code == 401


def test_shared_token_cannot_issue_new_founder_credentials(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    founder(client)
    assert client.post(API + "/api-token", json={}).status_code == 401


@pytest.mark.parametrize("route", ["/ui/members/promote", "/ui/api/console/members/promote"])
def test_shared_founder_cannot_grant_enrollment_entitlement(head_store, monkeypatch, route):
    client, _ = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    invitation(head_store, "one")
    assert login(client, "G", EMAIL, provider="google", invite="one") == "/ui/home"
    uid = claims(client)["uid"]
    token = founder(client)
    body = {"identity_id": uid, "org_id": "one"}
    response = client.post(route, json=body) if "/api/" in route else client.post(route, data=body)
    assert response.status_code == 403
    assert head_store.get_identity(uid, org_id="one").role == "engineer"
    pending = finish(client, begin(client))
    assert pending.status_code == 200 and "Founder approval pending" in pending.text
    assert client.cookies[COOKIE] == token


def test_expired_provider_proof_cannot_link(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    exchange = signin.exchange_profile

    def older_proof(*args):
        return replace(exchange(*args), verified_at=1)

    monkeypatch.setattr(signin, "exchange_profile", older_proof)
    assert login(client, "S", EMAIL) == "/signup/choose"
    assert client.post(API + "/create", json={"org_name": "One"}).status_code == 200
    assert link(client, "google").status_code == 401


def test_another_projects_founder_needs_independent_approval(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "G", EMAIL, provider="google") == "/signup/choose"
    assert client.post(API + "/create", json={"org_name": "Two"}).status_code == 200
    head_store.create_org("one", "One")
    token = founder(client)
    assert finish(client, begin(client)).status_code == 200
    assert approve(monkeypatch, org="two").exit_code != 0
    assert approve(monkeypatch).exit_code == 0
    head_store.revoke_token(token)
    assert link(client, "google").status_code == 401
    assert login(client, "G", EMAIL, provider="google") == "/ui"
    choices = client.get("/ui/api/projects").json()["items"]
    assert [choice["org_id"] for choice in choices] == ["two"]


def test_seat_requires_existing_operator_secrets(head_store, tmp_path, monkeypatch):
    for name in ("JWT_SECRET", "ADMIN_TOKEN"):
        monkeypatch.delenv("MANTHANA_SERVER_" + name, raising=False)
    head_store.create_org("one", "One")
    path = tmp_path / "server-secrets.toml"
    original = '[secrets]\nadmin_token="operator"\n'
    path.write_text(original)
    result = CliRunner().invoke(cli.app, [
        "user-token", "--org", "one", "--user-id", "person", "--role", "founder",
        "--data", str(tmp_path),
    ])
    assert result.exit_code != 0
    assert path.read_text() == original


def test_approval_membership_and_receipt_roll_back_together(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    head_store.create_org("one", "One")
    token = founder(client)
    assert finish(client, begin(client)).status_code == 200
    assert approve(monkeypatch).exit_code == 0

    write = signin.set_membership

    def interrupted(*args):
        write(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as scope:
        scope.setattr(signin, "set_membership", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            finish(client, begin(client))
    assert client.cookies[COOKIE] == token
    with head_store.transaction() as db:
        assert find_user(db, IdentityKey("google", GOOGLE_ISSUER, "G")) is None
    assert finish(client, begin(client)).headers["location"] == "/ui"
    assert claims(client)["role"] == "founder"
