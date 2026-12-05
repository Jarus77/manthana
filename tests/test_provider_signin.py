"""Browser sign-in and atomic project membership on both supported databases."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app, signin
from manthana.server.auth import (
    AuthError,
    issue_oauth_state,
    issue_pending_signup,
    verify_engineer_token,
    verify_founder_token,
    verify_team_token,
)
from manthana.server.directory import activate_foundation
from manthana.server.identity import GOOGLE_ISSUER, IdentityKey
from manthana.server.llm import ScriptedProvider
from manthana.server.migrations.runner import migrate
from manthana.server.signup import PENDING_COOKIE, STATE_COOKIE
from manthana.server.storage import InMemoryObjectStore
from manthana.server.ui import COOKIE, session_for
from sqlalchemy import text

SECRET = "s" * 40
PROJECTS = "/ui/api/projects"
API = "/ui/api/signup"


def browser(store, monkeypatch, *, google=True, hosted_domain=None, slack_verified_at=None):
    config = ServerConfig(
        jwt_secret=SECRET, admin_token="admin", enable_self_serve_signup=True,
        google_client_id="g" if google else "", google_client_secret="g" if google else "",
        slack_client_id="s", slack_client_secret="s", public_url="https://example.org",
    )
    app = create_app(config, store, InMemoryObjectStore(), ScriptedProvider([]))

    def exchange(config, provider, code, redirect_uri, nonce):
        subject, email = code.split("|")
        issuer = GOOGLE_ISSUER if provider == "google" else "https://slack.com/T1"
        assert redirect_uri == f"https://example.org/ui/auth/{provider}/callback" and nonce
        return signin.VerifiedIdentity(
            IdentityKey(provider, issuer, subject), email, "Person", hosted_domain,
            slack_email_verified_at=slack_verified_at,
        )

    monkeypatch.setattr(signin, "exchange_profile", exchange)
    return TestClient(app, follow_redirects=False), config


def start(client, provider="slack", invite=""):
    r = client.get(f"/ui/auth/{provider}", params={"invite": invite})
    assert r.status_code == 303
    url = urlsplit(r.headers["location"])
    assert url.hostname == ("slack.com" if provider == "slack" else "accounts.google.com")
    params = parse_qs(url.query)
    assert params["nonce"]
    return params["state"][0]


def login(client, subject, email, *, invite="", provider="slack"):
    state = start(client, provider, invite)
    return client.get(f"/ui/auth/{provider}/callback", params={
        "code": f"{subject}|{email}", "state": state,
    }).headers["location"]


def invitation(store, org, *, actor=None, uses=1):
    store.create_invite(org, org_id=org, team_id="room", actor=actor, uses=uses,
                        expires_at=datetime.now(UTC) + timedelta(days=1))


def claims(client):
    return jwt.decode(client.cookies[COOKIE], SECRET, algorithms=["HS256"])


def test_returning_subject_projects_and_capture_attribution(head_store, monkeypatch):
    client, config = browser(head_store, monkeypatch, google=False)
    assert client.get("/ui/auth/google").status_code == 404
    assert login(client, "U", "first@company.test") == "/signup/choose"
    assert client.post(f"{API}/create", json={"org_name": "Zulu"}).status_code == 200
    uid = claims(client)["uid"]
    for verifier in (verify_team_token, verify_founder_token, verify_engineer_token):
        with pytest.raises(AuthError):
            verifier(SECRET, client.cookies[COOKIE])
    invitation(head_store, "zulu", uses=2)
    assert login(client, "U", "renamed@company.test", invite="zulu") == "/ui"
    assert head_store.get_invite("zulu").uses_left == 2
    assert head_store.get_identity(uid).email == "renamed@company.test"
    head_store.create_org("alpha", "Alpha")
    invitation(head_store, "alpha")
    assert login(client, "U", "renamed@company.test", invite="alpha") == "/ui/home"
    session = session_for(config, client.cookies[COOKIE], head_store)
    assert session and session.user_id == uid and session.actor is None and session.author == uid
    head_store.upsert_actor("captured", "alpha", "room")
    with head_store.transaction() as db:
        db.execute(text("UPDATE project_memberships SET capture_actor_id='captured' "
                        "WHERE org_id='alpha' AND user_id=:uid"), {"uid": uid})
    bound = session_for(config, client.cookies[COOKIE], head_store)
    assert bound and bound.actor == "captured" and bound.author == uid
    assert login(client, "U", "renamed@company.test") == "/ui/home"
    token = client.cookies[COOKIE]
    assert client.post(f"{PROJECTS}/missing/select", json={}).status_code == 403
    assert client.post(f"{PROJECTS}/zulu/select", json={}).status_code == 200
    assert client.cookies[COOKIE] != token
    assert login(client, "U", "renamed@company.test") == "/ui"
    client.cookies.clear()
    assert login(client, "U", "renamed@company.test") == "/ui/home"  # sorted fallback
    assert client.post(f"{PROJECTS}/zulu/select", json={}).status_code == 200
    with head_store.transaction() as db:
        db.execute(text("DELETE FROM project_memberships WHERE org_id='zulu'"))
    assert session_for(config, client.cookies[COOKIE], head_store) is None
    assert client.post(f"{PROJECTS}/zulu/select", json={}).status_code == 403
    assert client.get(PROJECTS).json()["items"] == [
        {"org_id": "alpha", "name": "Alpha", "role": "engineer"}]
    assert client.post(f"{PROJECTS}/alpha/select", json={}).status_code == 200
    assert claims(client)["org"] == "alpha"


def test_cancelled_callback_spends_state(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    state = start(client)
    cookies = dict(client.cookies)
    callback = "/ui/auth/slack/callback"
    assert "error=" in client.get(callback, params={
        "state": state, "error": "access_denied"}).headers["location"]
    client.cookies.clear()
    client.cookies.update(cookies)
    assert "error=" in client.get(callback, params={
        "state": state, "code": "U|u@example.org"}).headers["location"]
    assert PENDING_COOKIE not in client.cookies and COOKIE not in client.cookies


def test_bound_invite_requires_verified_recipient(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch, slack_verified_at=int(time()))
    head_store.create_org("one", "One")
    invitation(head_store, "one", actor=" BOB@Example.org ")
    assert "error=invite" in login(client, "a", "other@example.org", invite="one")
    assert head_store.get_invite("one").uses_left == 1
    assert not head_store.list_identities("one")
    assert login(client, "b", "bob@example.org", invite="one") == "/ui/home"
    assert head_store.get_invite("one").uses_left == 0


@pytest.mark.parametrize(("provider", "hd", "verified_at"), [
    ("google", None, None), ("google", "different.org", None),
    ("slack", None, None), ("slack", None, 1),
])
def test_stale_or_unproven_mailbox_has_no_address_grants(
    head_store, monkeypatch, provider, hd, verified_at,
):
    client, _ = browser(head_store, monkeypatch, hosted_domain=hd, slack_verified_at=verified_at)
    head_store.create_org("one", "One")
    head_store.claim_domain("example.org", "one")
    invitation(head_store, "one", actor="u@example.org")

    assert login(client, "U", "u@example.org", provider=provider) == "/signup/choose"
    assert client.get(f"{API}/pending").json()["join_org_id"] is None
    assert client.post(f"{API}/join", json={"org_id": "one"}).status_code == 400
    assert login(client, "U", "u@example.org", provider=provider, invite="one") == (
        "/signup?error=invite"
    )
    assert head_store.get_invite("one").uses_left == 1
    assert not head_store.list_identities("one")

    assert login(client, "V", "v@unclaimed.org", provider=provider) == "/signup/choose"
    assert client.post(f"{API}/create", json={"org_name": "New"}).status_code == 200
    assert head_store.get_org_by_domain("unclaimed.org") is None


def test_slack_mailbox_proof_can_expire_in_the_chooser(head_store, monkeypatch):
    verified_at = int(time())
    client, _ = browser(head_store, monkeypatch, slack_verified_at=verified_at)
    head_store.create_org("one", "One")
    head_store.claim_domain("example.org", "one")

    assert login(client, "U", "u@example.org") == "/signup/choose"
    assert client.get(f"{API}/pending").json()["join_org_id"] == "one"
    # The browser proof is valid for 30 minutes. Mailbox proof expires first.
    monkeypatch.setattr(signin.time, "time", lambda: verified_at + 601)
    assert client.post(f"{API}/join", json={"org_id": "one"}).status_code == 400
    assert not head_store.list_identities("one")
    assert client.get(f"{API}/pending").json()["join_org_id"] is None


def test_pending_rolls_back_with_failed_create_and_replay(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "U", "test@example.org") == "/signup/choose"
    proof = dict(client.cookies)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("team failure")
        patch.setattr(head_store, "create_team", fail)
        with pytest.raises(RuntimeError, match="team failure"):
            client.post(f"{API}/create", json={"org_name": "Test"})
    assert head_store.list_orgs() == []
    assert client.get(f"{API}/pending").json()["email"] == "test@example.org"
    assert client.post(f"{API}/create", json={"org_name": "Test"}).status_code == 200
    client.cookies.clear()
    client.cookies.update(proof)
    assert client.post(f"{API}/create", json={"org_name": "Again"}).status_code == 401
    assert [o.id for o in head_store.list_orgs()] == ["test"]


def test_final_invite_use_contended(head_store, monkeypatch):
    head_store.create_org("one", "One")
    invitation(head_store, "one")
    entrants = [browser(head_store, monkeypatch)[0] for _ in range(2)]
    states = [start(client, invite="one") for client in entrants]
    barrier = Barrier(2)

    def finish(idx: int):
        barrier.wait(timeout=5)
        return entrants[idx].get("/ui/auth/slack/callback", params={
            "state": states[idx], "code": f"{idx}|{idx}@example.org",
        }).headers["location"]

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(finish, i) for i in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == ["/signup?error=invite", "/ui/home"]
    assert len(head_store.list_identities("one")) == 1
    assert head_store.get_invite("one").uses_left == 0


def test_legacy_google_cookie_survives_overlap_and_expires_on_activation(legacy_db, monkeypatch):
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    client, _ = browser(store, monkeypatch)
    assert client.get("/ui/auth/slack").status_code == 404
    state = issue_oauth_state(SECRET, nonce="old")
    client.cookies.set(STATE_COOKIE, state)
    # The old replica's start did not send an OIDC nonce.
    from manthana.server import signup
    monkeypatch.setattr(signup, "exchange_code_for_profile", lambda *args: {
        "sub": "legacy-founder", "email": "new@work.org", "email_verified": True})
    r = client.get("/ui/auth/google/callback", params={"state": state, "code": "c"})
    assert r.headers["location"] == "/ui"
    assert verify_founder_token(SECRET, client.cookies[COOKIE]).org_id == "legacy-org"
    pending = issue_pending_signup(SECRET, identity_id="google:a", email="a@work.org")
    client.cookies.set(PENDING_COOKIE, pending)
    assert client.get(f"{API}/pending").status_code == 200
    activate_foundation(store)
    assert client.post(f"{API}/create", json={"org_name": "Stale"}).status_code == 401
    assert store.get_org("stale") is None


def test_legacy_pending_replay_cannot_provision_an_orphan(legacy_db, monkeypatch):
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    client, _ = browser(store, monkeypatch)
    token = issue_pending_signup(SECRET, identity_id="google:new", email="new@example.org")
    client.cookies.set(PENDING_COOKIE, token)
    assert client.post(f"{API}/create", json={"org_name": "First"}).status_code == 200
    client.cookies.clear()
    client.cookies.set(PENDING_COOKIE, token)
    assert client.post(f"{API}/create", json={"org_name": "Replay"}).status_code == 409
    assert store.get_org("replay") is None


@pytest.mark.parametrize("operation", ["create", "domain", "invite"])
def test_failure_after_membership_write_is_atomic(head_store, monkeypatch, operation):
    client, _ = browser(head_store, monkeypatch, slack_verified_at=int(time()))
    if operation != "create":
        head_store.create_org("one", "One")
        head_store.claim_domain("example.org", "one")
        invitation(head_store, "one")
    before = head_store.org_footprint("one")
    if operation != "invite":
        assert login(client, "user", "u@example.org") == "/signup/choose"

    write_role = signin.set_membership

    def fail_after_write(*args):
        write_role(*args)
        raise RuntimeError("after membership")

    monkeypatch.setattr(signin, "set_membership", fail_after_write)
    with pytest.raises(RuntimeError, match="after membership"):
        if operation == "invite":
            login(client, "user", "u@example.org", invite="one")
        elif operation == "domain":
            client.post(f"{API}/join", json={"org_id": "one"})
        else:
            client.post(f"{API}/create", json={"org_name": "One"})

    assert head_store.org_footprint("one") == before
    with head_store.transaction() as db:
        for table in ("users", "linked_identities", "project_memberships"):
            assert db.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
    if operation == "invite":
        assert head_store.get_invite("one").uses_left == 1
    else:
        assert client.get(f"{API}/pending").status_code == 200


def test_selection_rotates_without_extending_provider_session(head_store, monkeypatch):
    client, _ = browser(head_store, monkeypatch)
    assert login(client, "U", "u@example.org") == "/signup/choose"
    assert client.post(f"{API}/create", json={"org_name": "One"}).status_code == 200
    original = claims(client)
    original["exp"] = int(datetime.now(UTC).timestamp()) + 60
    client.cookies.clear()
    client.cookies.set(COOKIE, jwt.encode(original, SECRET, algorithm="HS256"),
                       domain="testserver.local", path="/ui")
    assert client.post(f"{PROJECTS}/one/select", json={}).status_code == 200
    rotated = claims(client)
    assert rotated["exp"] == original["exp"] and rotated["jti"] != original["jti"]


@pytest.mark.parametrize("operation", ["create", "join"])
def test_v079_pending_work_address_refreshes_google_proof(legacy_db, monkeypatch, operation):
    from manthana.server import signup

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    client, _ = browser(store, monkeypatch)
    if operation == "join":
        store.claim_domain("example.org", "legacy-org")
    # Exact payload issued by v0.7.9, independent of the current issuer.
    old_cookie = jwt.encode({
        "sub": "google:new", "email": "new@example.org", "name": "New User",
        "scope": "signup_pending", "exp": int(time()) + 1800,
    }, SECRET, algorithm="HS256")
    client.cookies.set(PENDING_COOKIE, old_cookie, domain="testserver.local", path="/ui")

    pending = client.get(f"{API}/pending")
    assert pending.status_code == 401
    assert pending.json()["detail"]["reauth"] == "/ui/auth/google"
    body = {"org_name": "New Project"} if operation == "create" else {"org_id": "legacy-org"}
    url = f"{API}/{operation}"
    restart = client.post(url, json=body)
    assert restart.json() == {"next": "/ui/auth/google"}
    assert store.get_identity("google:new") is None
    assert store.get_org("new-project") is None

    monkeypatch.setattr(signup, "exchange_code_for_profile", lambda *args: {
        "sub": "new", "email": "new@example.org", "email_verified": True, "hd": "example.org",
    })
    oauth = client.get(restart.json()["next"])
    state = parse_qs(urlsplit(oauth.headers["location"]).query)["state"][0]
    response = client.get("/ui/auth/google/callback", params={"state": state, "code": "fresh"})
    assert response.headers["location"] == "/signup/choose"
    expected = "new-project" if operation == "create" else "legacy-org"
    assert client.get(f"{API}/pending").json()["join_org_id"] == (
        None if operation == "create" else expected
    )
    assert client.post(url, json=body).json()["org_id"] == expected
    assert store.get_org_by_domain("example.org") == expected
    identity = store.get_identity("google:new")
    assert identity and identity.org_id == expected
    assert identity.role == ("founder" if operation == "create" else "engineer")
