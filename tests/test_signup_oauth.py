"""Self-serve onboarding through Google sign-in.

The contract under test is the one that lets the operator stop hand-onboarding
every startup, without giving anything away in the process:

  * a stranger can create their own org and immediately get an engineer install line
  * the second person from a work domain JOINS as an engineer, never as a founder
  * a personal address is never treated as a company
  * an invite link is how anyone (personal address included) joins a team in a browser
  * two self-serve orgs get two distinct team rows (TeamRow.id is a global PK)
  * a forged or replayed sign-in cannot mint a session

The pages moved into React, so these drive the JSON API and assert redirect
targets rather than scraping HTML. Every behavioural assertion is the same one it
was before the move — that is the point of porting them rather than rewriting.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.auth import (
    AuthError,
    issue_oauth_state,
    issue_pending_signup,
    verify_founder_token,
    verify_pending_signup,
)
from manthana.server.identity import GOOGLE_ISSUER, IdentityKey
from manthana.server.llm import ScriptedProvider
from manthana.server.signin import VerifiedIdentity
from manthana.server.signup import BROWSER_COOKIE, PENDING_COOKIE, STATE_COOKIE
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import OrgQuotaRow
from manthana.server.ui import COOKIE

_SECRET = "x" * 40
API = "/ui/api/signup"


def _make(*, signup: bool = True, store: ServerStore | None = None):
    config = ServerConfig(
        jwt_secret=_SECRET,
        admin_token="adm",
        enable_self_serve_signup=signup,
        google_client_id="cid" if signup else "",
        google_client_secret="sec" if signup else "",
        public_url="https://api.example.com",
    )
    store = store or ServerStore.open("sqlite://")
    client = TestClient(
        create_app(config, store, InMemoryObjectStore(), ScriptedProvider([])),
        follow_redirects=False, headers={"Origin": config.public_url},
    )
    return client, config, store


def _role(store: ServerStore, identity_id: str) -> str:
    """The stored role, asserting the identity exists — a missing row is a failure
    of the test's premise, not a role to compare against."""
    row = store.get_identity(identity_id)
    assert row is not None, f"no identity {identity_id}"
    return row.role


def _named_founder_org(token: str) -> str:
    claims = jwt.decode(token, _SECRET, algorithms=["HS256"])
    assert claims["scope"] == "user" and claims["role"] == "founder"
    assert claims["uid"] and claims["jti"]
    return claims["org"]


def _profile(monkeypatch, sub: str, email: str, name: str = "", verified: bool = True):
    from manthana.server import signin

    def exchange(config, provider, code, redirect_uri, nonce):
        if not verified:
            raise signin.UnverifiedEmail("Verified email required")
        assert provider == "google" and nonce
        return VerifiedIdentity(IdentityKey("google", GOOGLE_ISSUER, sub), email, name,
                                hosted_domain=email.rpartition("@")[2])

    monkeypatch.setattr(signin, "exchange_profile", exchange)


def _sign_in(client, monkeypatch, sub: str, email: str, name: str = "", invite: str = ""):
    _profile(monkeypatch, sub, email, name)
    start = client.get("/ui/auth/google", params={"invite": invite})
    assert start.status_code == 303
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    return client.get("/ui/auth/google/callback", params={"code": "authcode", "state": state})


def _create(client, org_name: str):
    return client.post(f"{API}/create", json={"org_name": org_name})


def _join(client, org_id: str):
    return client.post(f"{API}/join", json={"org_id": org_id})


# ── creating an org ────────────────────────────────────────────────────────
def test_new_founder_creates_org_and_gets_engineer_install_line(monkeypatch) -> None:
    client, config, store = _make()

    resp = _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com", "Priya")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/signup/choose"
    assert PENDING_COOKIE in client.cookies

    pending = client.get(f"{API}/pending").json()
    assert pending["email"] == "priya@acmeco.com"
    assert pending["display_name"] == "Priya"
    assert pending["join_org_id"] is None  # nobody has claimed acmeco.com yet

    created = _create(client, "Acme Co")
    assert created.status_code == 200
    assert created.json()["next"] == "/welcome"

    # The org exists, the founder holds a founder session, and it is THEIR org.
    org_id = _named_founder_org(client.cookies[COOKIE])
    assert store.get_org(org_id) is not None
    assert store.get_org_by_domain("acmeco.com") == org_id

    welcome = client.post(f"{API}/welcome", json={}).json()
    # The whole point: the two lines an engineer runs, without an operator.
    assert welcome["setup_line"].startswith("manthana setup mia_")
    assert "install.sh" in welcome["install_line"]
    assert "/ui/join?code=" in welcome["join_url"]
    assert welcome["org_name"] == "Acme Co"


def test_self_serve_org_has_no_quota_row_so_it_is_uncapped(monkeypatch) -> None:
    """Deliberate current policy: grow first, meter later. An absent OrgQuotaRow
    means the org falls back to the server default."""
    from sqlmodel import Session, select

    client, config, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")

    org_id = _named_founder_org(client.cookies[COOKIE])
    assert store.get_org_quota(org_id) is None
    with Session(store._engine) as db:  # noqa: SLF001 - asserting a row's absence
        assert db.exec(select(OrgQuotaRow)).all() == []


def test_org_creation_is_decided_by_the_insert_not_a_preceding_read() -> None:
    """The race that would put two companies in one tenant: both signups read the
    same id as free, then both write. The insert has to be what arbitrates, so the
    second attempt on a taken id must fail rather than take the tenant over."""
    _, _, store = _make()
    assert store.create_org_if_absent("acme", "Acme One") is True
    assert store.create_org_if_absent("acme", "Acme Two") is False
    org = store.get_org("acme")
    assert org is not None and org.name == "Acme One"  # not overwritten


def test_claim_org_id_walks_past_taken_ids() -> None:
    from manthana.server.signup import claim_org_id

    _, _, store = _make()
    assert claim_org_id(store, "acme", "Acme") == "acme"
    assert claim_org_id(store, "acme", "Acme") == "acme-2"
    assert claim_org_id(store, "acme", "Acme") == "acme-3"


def test_two_orgs_get_distinct_team_rows(monkeypatch) -> None:
    """Regression: TeamRow.id is a GLOBAL primary key and create_team upserts on
    it, so naming every self-serve org's team "core" would make each new signup
    silently overwrite the previous org's team row."""
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "a@alpha.com")
    _create(client, "Alpha")
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "b@beta.com")
    _create(client, "Beta")

    alpha = store.list_teams("alpha")
    beta = store.list_teams("beta")
    assert len(alpha) == 1 and len(beta) == 1
    assert alpha[0].id != beta[0].id
    assert alpha[0].org_id == "alpha" and beta[0].org_id == "beta"


def test_same_org_name_does_not_land_in_the_first_tenant(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "a@alpha.com")
    _create(client, "Acme")
    first = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "b@other.com")
    _create(client, "Acme")
    second = _named_founder_org(client.cookies[COOKIE])
    assert first != second


# ── joining an existing org ────────────────────────────────────────────────
def test_second_person_from_work_domain_joins_as_engineer(monkeypatch) -> None:
    client, config, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()

    _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com", "Dev")
    offer = client.get(f"{API}/pending").json()
    assert offer["join_org_id"] == org_id
    assert offer["join_org_name"] == "Acme Co"

    joined = _join(client, org_id)
    assert joined.status_code == 200
    # Engineer, not founder: they land on the wiki and the console is not theirs.
    assert joined.json()["next"] == "/home"
    with pytest.raises(AuthError):
        verify_founder_token(_SECRET, client.cookies[COOKIE])
    assert client.get("/ui").headers["location"] == "/ui/home"

    roles = {i.email: i.role for i in store.list_identities(org_id)}
    assert roles == {"priya@acmeco.com": "founder", "dev@acmeco.com": "engineer"}


def test_join_cannot_reach_an_org_the_domain_does_not_own(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    victim = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()

    # An unrelated domain posts the victim's org id straight at the join route.
    _sign_in(client, monkeypatch, "sub-9", "mallory@evil.com")
    resp = _join(client, victim)
    assert resp.status_code == 400
    assert len(store.list_identities(victim)) == 1


def test_personal_email_is_never_offered_an_existing_org(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "one@gmail.com")
    _create(client, "Solo")
    assert store.get_org_by_domain("gmail.com") is None  # never claimed
    client.cookies.clear()

    _sign_in(client, monkeypatch, "sub-2", "two@gmail.com")
    assert client.get(f"{API}/pending").json()["join_org_id"] is None


def test_invite_link_joins_any_address_as_engineer(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.post(f"{API}/welcome", json={})  # mints the org's shared invite
    code = next(i.code for i in store.list_invites(org_id) if i.actor is None)
    client.cookies.clear()

    # The join page asks who is inviting; unauthenticated by design, like /v1/enroll.
    named = client.get(f"{API}/invite", params={"code": code})
    assert named.status_code == 200 and named.json()["org_name"] == "Acme Co"

    resp = _sign_in(client, monkeypatch, "sub-3", "contractor@gmail.com", invite=code)
    assert resp.status_code == 303 and resp.headers["location"] == "/ui/home"
    assert [i.role for i in store.list_identities(org_id) if i.email.endswith("gmail.com")] == [
        "engineer"
    ]


def test_unknown_invite_link_is_rejected() -> None:
    client, _, _ = _make()
    assert client.get(f"{API}/invite", params={"code": "nope"}).status_code == 404


def test_existing_member_following_another_orgs_invite_joins_as_engineer(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    client.cookies.clear()

    # A second, unrelated org mints an invite.
    _sign_in(client, monkeypatch, "sub-2", "boss@betaco.com")
    _create(client, "Beta Co")
    beta = _named_founder_org(client.cookies[COOKIE])
    client.post(f"{API}/welcome", json={})
    code = next(i.code for i in store.list_invites(beta) if i.actor is None)
    uses_before = next(i.uses_left for i in store.list_invites(beta) if i.code == code)
    client.cookies.clear()

    resp = _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com", invite=code)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/ui/home"
    assert next(i.uses_left for i in store.list_invites(beta) if i.code == code) == uses_before - 1
    assert client.get("/ui/api/projects").json() == {"items": [
        {"org_id": "acme-co", "name": "Acme Co", "role": "founder"},
        {"org_id": beta, "name": "Beta Co", "role": "engineer"},
    ]}
    assert client.post("/ui/api/projects/acme-co/select", json={}).status_code == 200
    detail = client.get(f"{API}/conflict", params={"code": code}).json()
    assert detail["your_org_name"] == "Acme Co"
    assert detail["invited_org_name"] == "Beta Co"
    assert detail["continue_to"] == "/ui"


def test_existing_member_following_another_orgs_invite_is_told_why(legacy_db, monkeypatch):
    """During overlap the old console still explains the single-project conflict."""
    from datetime import UTC, datetime, timedelta

    from manthana.server import signup
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    client, _, store = _make(store=ServerStore(legacy_db))
    store.create_org("second", "Second")
    store.create_invite("foreign", org_id="second", team_id="other",
                        expires_at=datetime.now(UTC) + timedelta(days=1))
    monkeypatch.setattr(signup, "exchange_code_for_profile", lambda *args: {
        "sub": "legacy-founder", "email": "renamed@work.org", "email_verified": True,
    })
    start = client.get("/ui/auth/google", params={"invite": "foreign"})
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert state == client.cookies[STATE_COOKIE]
    r = client.get("/ui/auth/google/callback", params={"state": state, "code": "c"})
    assert r.headers["location"] == "/signup/conflict?code=foreign"
    assert verify_founder_token(_SECRET, client.cookies[COOKIE]).org_id == "legacy-org"
    invite = store.get_invite("foreign")
    assert invite and invite.uses_left == 1
    assert client.get(f"{API}/conflict", params={"code": "foreign"}).json() == {
        "your_org_name": "Legacy Org", "invited_org_name": "Second", "continue_to": "/ui",
    }


def test_conflict_detail_needs_a_session(monkeypatch) -> None:
    """It names two orgs, so it must never answer an anonymous caller probing
    invite codes for the org behind them."""
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.post(f"{API}/welcome", json={})
    code = next(i.code for i in store.list_invites(org_id) if i.actor is None)
    client.cookies.clear()

    assert client.get(f"{API}/conflict", params={"code": code}).status_code == 401


def test_returning_founder_lands_on_the_console_not_onboarding(monkeypatch) -> None:
    """The welcome page is onboarding — right exactly once. It stays reachable from
    the console for whenever they need the install lines again."""
    client, _, _ = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    assert _create(client, "Acme Co").json()["next"] == "/welcome"  # first time
    assert "/ui/welcome" in client.get("/ui").text  # and a door back to it
    client.cookies.clear()

    resp = _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    assert resp.headers["location"] == "/ui"  # thereafter: the console


def test_returning_user_goes_straight_back_in(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()

    resp = _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    assert resp.status_code == 303 and resp.headers["location"] == "/ui"
    assert _named_founder_org(client.cookies[COOKIE]) == org_id
    assert len(store.list_identities(org_id)) == 1  # not duplicated


# ── promotion ──────────────────────────────────────────────────────────────
def test_founder_promotes_an_engineer_and_cannot_reach_another_org(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    founder_cookie = client.cookies[COOKIE]
    org_id = _named_founder_org(founder_cookie)
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com")
    _join(client, org_id)
    client.cookies.clear()

    # An outsider's org, to prove promotion is tenant-scoped.
    _sign_in(client, monkeypatch, "sub-9", "solo@other.com")
    _create(client, "Other")
    outsider = client.cookies[COOKIE]
    client.cookies.clear()

    client.cookies.set(COOKIE, outsider)
    promote = {"identity_id": "google:sub-2"}
    assert client.post("/ui/members/promote", data=promote).status_code == 404
    assert _role(store, "google:sub-2") == "engineer"

    client.cookies.clear()
    client.cookies.set(COOKIE, founder_cookie)
    assert client.post("/ui/members/promote", data=promote).status_code == 303
    assert _role(store, "google:sub-2") == "founder"


def test_promotion_survives_the_promoted_person_signing_in_again(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    founder_cookie = client.cookies[COOKIE]
    org_id = _named_founder_org(founder_cookie)
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com")
    _join(client, org_id)
    client.cookies.clear()
    client.cookies.set(COOKIE, founder_cookie)
    client.post("/ui/members/promote", data={"identity_id": "google:sub-2"})
    client.cookies.clear()

    resp = _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com")
    assert resp.headers["location"] == "/ui"  # a founder's landing, not the wiki
    assert _named_founder_org(client.cookies[COOKIE]) == org_id


# ── the sign-in itself ─────────────────────────────────────────────────────
def test_callback_requires_the_state_it_set(monkeypatch) -> None:
    """Signature alone is not enough: an attacker who starts their own sign-in
    holds a validly signed state, and could otherwise replay it into someone
    else's browser."""
    origin, _, _ = _make()
    other = TestClient(origin.app, follow_redirects=False)
    _profile(monkeypatch, "sub-1", "priya@acmeco.com")
    start = origin.get("/ui/auth/google")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert other.get("/ui/auth/google").status_code == 303
    assert origin.cookies[STATE_COOKIE] != other.cookies[STATE_COOKIE]

    params = {"code": "c", "state": state}
    callback = "/ui/auth/google/callback"
    rejected = other.get(callback, params=params)
    assert rejected.status_code == 303
    assert rejected.headers["location"] == "/signup?error=expired"
    assert COOKIE not in other.cookies and PENDING_COOKIE not in other.cookies

    assert origin.get(callback, params=params).headers["location"] == "/signup/choose"
    assert _create(origin, "Acme").status_code == 200
    assert _named_founder_org(origin.cookies[COOKIE]) == "acme"


def test_callback_rejects_a_garbage_state(monkeypatch) -> None:
    client, _, _ = _make()
    _profile(monkeypatch, "sub-1", "priya@acmeco.com")
    client.cookies.set(STATE_COOKIE, "not-a-jwt")
    resp = client.get("/ui/auth/google/callback", params={"code": "c", "state": "not-a-jwt"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/signup?error=expired"
    assert COOKIE not in client.cookies


def test_unverified_google_email_is_refused(monkeypatch) -> None:
    client, _, store = _make()
    _profile(monkeypatch, "sub-1", "priya@acmeco.com", verified=False)
    start = client.get("/ui/auth/google")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    resp = client.get(
        "/ui/auth/google/callback",
        params={"code": "c", "state": state},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/signup?error=unverified"
    assert store.list_orgs() == []


def test_an_oauth_state_cannot_be_used_as_a_verified_profile() -> None:
    """The two are signed with the same secret, so they are separated by SCOPE.
    Without that, a stranger could take the state from their own sign-in and post
    it as a pending profile carrying any email they like — and with it claim
    another company's domain."""
    state = issue_oauth_state(_SECRET, nonce="google:sub-x", invite="ceo@victim.com")
    with pytest.raises(AuthError):
        verify_pending_signup(_SECRET, state)


def test_forged_pending_cookie_cannot_create_an_org(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "new", "new@gmail.com")
    assert client.cookies[BROWSER_COOKIE]
    original = client.cookies[PENDING_COOKIE]
    header, payload, signature = original.split(".")
    changed = ("A" if signature[0] != "A" else "B") + signature[1:]
    client.cookies.set(PENDING_COOKIE, f"{header}.{payload}.{changed}",
                       domain="testserver.local", path="/ui")
    assert _create(client, "Acme").status_code == 401
    assert store.list_orgs() == []
    client.cookies.set(PENDING_COOKIE, original, domain="testserver.local", path="/ui")
    assert _create(client, "Acme").status_code == 200


@pytest.mark.parametrize("return_via", ["google", "token"])
def test_switching_accounts_replaces_the_browser_identity(monkeypatch, return_via):
    client, _, _ = _make()
    _sign_in(client, monkeypatch, "founder", "founder@gmail.com")
    assert _create(client, "First").status_code == 200
    founder_token = client.cookies[COOKIE]
    _sign_in(client, monkeypatch, "new", "new@gmail.com")
    assert client.get(f"{API}/pending").json()["email"] == "new@gmail.com"
    assert COOKIE not in client.cookies
    assert client.get("/ui/api/projects").status_code == 401

    if return_via == "google":
        _sign_in(client, monkeypatch, "founder", "founder@gmail.com")
    else:
        assert client.post("/ui/api/wiki/login", json={"token": founder_token}).status_code == 200
    assert _named_founder_org(client.cookies[COOKIE]) == "first"
    assert PENDING_COOKIE not in client.cookies and BROWSER_COOKIE not in client.cookies
    assert _create(client, "Second").status_code == 401


def test_named_projects_available_with_signup_disabled(monkeypatch):
    client, _, store = _make()
    _sign_in(client, monkeypatch, "founder", "founder@gmail.com")
    assert _create(client, "First").status_code == 200
    closed, _, _ = _make(signup=False, store=store)
    closed.cookies.set(COOKIE, client.cookies[COOKIE], domain="testserver.local", path="/ui")
    assert closed.get("/ui/api/projects").json() == {"items": [
        {"org_id": "first", "name": "First", "role": "founder"},
    ]}
    assert closed.post("/ui/api/projects/first/select", json={}).status_code == 200


def test_a_correctly_signed_pending_cookie_is_honoured(legacy_db) -> None:
    """The other half of the check above: the scope test rejects foreign tokens,
    not everything."""
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    client, _, store = _make(store=ServerStore(legacy_db))
    client.cookies.set(
        PENDING_COOKIE,
        issue_pending_signup(_SECRET, identity_id="google:sub-1", email="a@acmeco.com"),
    )
    assert _create(client, "Acme").status_code == 200
    assert store.get_identity("google:sub-1") is not None
    assert store.get_org_by_domain("acmeco.com") is None


# ── the feature flag ───────────────────────────────────────────────────────
def test_signup_surface_absent_when_disabled() -> None:
    client, _, _ = _make(signup=False)
    for path in ("/ui/signup", "/ui/auth/google", "/ui/welcome", f"{API}/pending"):
        assert client.get(path).status_code == 404, path
    assert "Sign in with Google" not in client.get("/ui/login").text


def test_login_hands_off_to_the_client_and_advertises_google() -> None:
    """There is one sign-in page and it is the client's. /ui/login stays as the
    redirect target of every unauthenticated route; whether to draw the Google
    button is answered by the public config, since a self-hosted server has no
    OAuth client and a button that 404s is worse than no button."""
    client, _, _ = _make()
    assert client.get("/ui/login").headers["location"] == "/login"
    assert client.get("/ui/api/config").json()["signup_enabled"] is True

    off, _, _ = _make(signup=False)
    assert off.get("/ui/api/config").json()["signup_enabled"] is False


def test_enabling_signup_without_an_oauth_client_fails_fast() -> None:
    with pytest.raises(ValueError, match="GOOGLE_CLIENT_ID"):
        ServerConfig(jwt_secret=_SECRET, admin_token="adm", enable_self_serve_signup=True)


# ── legacy URLs keep working ───────────────────────────────────────────────
def test_old_signup_urls_hand_off_to_the_client() -> None:
    """These are printed in welcome blocks, pasted into Slack, and linked from the
    console. They must not 404 just because the pages moved into React."""
    client, _, _ = _make()
    assert client.get("/ui/signup").headers["location"] == "/signup"
    assert client.get("/ui/welcome").headers["location"] == "/welcome"
    assert client.get("/ui/join", params={"code": "abc"}).headers["location"] == "/join?code=abc"


# ── the credentials handed out ─────────────────────────────────────────────
def test_browser_session_is_short_and_api_token_is_long(monkeypatch) -> None:
    """A stolen cookie should expire in weeks; the year-long credential is created
    deliberately, from the console, and is revocable."""
    import jwt

    client, config, _ = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    session_exp = jwt.decode(client.cookies[COOKIE], _SECRET, algorithms=["HS256"])["exp"]

    resp = client.post(f"{API}/api-token", json={})
    assert resp.status_code == 200
    token = resp.json()["token"]
    assert jwt.decode(token, _SECRET, algorithms=["HS256"])["exp"] > session_exp
    assert _named_founder_org(token) == _named_founder_org(client.cookies[COOKIE])


def test_engineer_cannot_mint_an_api_token(monkeypatch) -> None:
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com")
    _join(client, org_id)

    assert client.post(f"{API}/api-token", json={}).status_code == 401


def test_engineer_cannot_read_the_welcome_payload(monkeypatch) -> None:
    """It carries the org's shared invite. An engineer has no team to set up, and
    handing them the invite line is not theirs to hand out."""
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    org_id = _named_founder_org(client.cookies[COOKIE])
    client.cookies.clear()
    _sign_in(client, monkeypatch, "sub-2", "dev@acmeco.com")
    _join(client, org_id)

    assert client.get(f"{API}/welcome").status_code == 403


def test_revoked_session_stops_working(monkeypatch) -> None:
    """Self-serve sessions are ordinary scoped JWTs, so the existing blocklist
    kills them like any other token."""
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")
    _create(client, "Acme Co")
    assert client.get(f"{API}/welcome").status_code == 200

    token = client.cookies[COOKIE]
    uid = jwt.decode(token, _SECRET, algorithms=["HS256"])["uid"]
    r = client.post("/v1/admin/revoke-token", json={"token": token, "reason": "test"},
                    headers={"X-Admin-Token": "adm"})
    assert r.status_code == 200
    assert (r.json()["scope"], r.json()["org_id"]) == ("user", "acme-co")
    assert store.list_revoked_tokens()[0].actor == uid
    assert client.get(f"{API}/welcome").status_code == 401
    assert client.get("/ui/api/projects").status_code == 401
    assert client.post("/ui/api/projects/acme-co/select", json={}).status_code == 401


# ── CSRF ───────────────────────────────────────────────────────────────────
def test_form_encoded_writes_are_refused(monkeypatch) -> None:
    """The /ui/api/ writes are cookie-authenticated, so the JSON content type is
    the CSRF control: a cross-site HTML form can only send form-urlencoded."""
    client, _, store = _make()
    _sign_in(client, monkeypatch, "sub-1", "priya@acmeco.com")

    resp = client.post(f"{API}/create", data={"org_name": "Acme"})

    assert resp.status_code == 415
    assert store.list_orgs() == []
