"""Provider signatures and single-use browser proofs. SPDX-License-Identifier: AGPL-3.0-or-later"""

import logging
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from manthana.server import signin
from manthana.server.auth import AuthError, sign_auth_reference, verify_auth_reference
from manthana.server.config import ServerConfig
from manthana.server.identity import IdentityKey
from manthana.server.migrations.runner import (
    SchemaMismatch,
    migrate,
    require_head,
    upgrade_connection,
)
from manthana.server.store import ServerStore
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

GOOGLE = "https://accounts.google.com"
SLACK = "https://slack.com"
PUBLIC = "https://wiki.example"
PROFILE_KEY = IdentityKey("google", GOOGLE, "user-1")


@pytest.fixture
def config():
    return ServerConfig(
        jwt_secret="z" * 40,
        admin_token="admin",
        enable_self_serve_signup=True,
        public_url=PUBLIC,
        google_client_id="google-client",
        google_client_secret="g-secret",
        slack_client_id="slack-client",
        slack_client_secret="s-secret",
    )


@pytest.fixture(scope="module")
def keys():
    return {
        kid: rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for kid in ("first", "next")
    }


@pytest.fixture
def token_responses():
    return []


@pytest.fixture
def exchange(config, keys, monkeypatch, token_responses):
    def run(
        provider="google",
        *,
        kid="first",
        signer=None,
        published=None,
        changes=None,
        omit=(),
        error=False,
        algorithm="RS256",
    ):
        slack = provider == "slack"
        uri = f"{PUBLIC}/ui/auth/{provider}/callback"
        now = int(time.time())
        claims = {
            "iss": SLACK if slack else GOOGLE,
            "aud": f"{provider}-client",
            "sub": "user-1",
            "iat": now,
            "exp": now + 600,
            "nonce": "round-trip",
            "email": "human@example.org",
            "email_verified": True,
            "name": "Human",
        }
        if slack:
            claims["https://slack.com/team_id"] = "T1"
        claims.update(changes or {})
        for name in omit:
            del claims[name]
        token = jwt.encode(claims, keys[signer or kid], algorithm=algorithm, headers={"kid": kid})
        jwks = [
            RSAAlgorithm.to_jwk(keys[k].public_key(), as_dict=True)
            | {"kid": k, "alg": "RS256", "use": "sig"}
            for k in (published or keys)
        ]

        def send(client, request, **kwargs):
            if request.method == "POST":
                expected = (
                    SLACK + "/api/openid.connect.token"
                    if slack
                    else ("https://oauth2.googleapis.com/token")
                )
                assert str(request.url) == expected
                assert parse_qs(request.content.decode()) == {
                    "code": ["private-code"],
                    "redirect_uri": [uri],
                    "client_id": [f"{provider}-client"],
                    "client_secret": ["s-secret" if slack else "g-secret"],
                    "grant_type": ["authorization_code"],
                }
                data = {"error": "sensitive-error-body"} if error else {"id_token": token}
                token_responses.append(data)
                return httpx.Response(400 if error else 200, json=data, request=request)
            expected = (
                SLACK + "/openid/connect/keys"
                if slack
                else ("https://www.googleapis.com/oauth2/v3/certs")
            )
            assert request.method == "GET" and str(request.url) == expected
            return httpx.Response(200, json={"keys": jwks}, request=request)

        monkeypatch.setattr(httpx.Client, "send", send)
        return signin.exchange_profile(config, provider, "private-code", uri, "round-trip")

    return run


@pytest.mark.parametrize("issuer", [GOOGLE, "accounts.google.com"])
def test_google_alias_and_key_rotation(exchange, issuer):
    for kid in ("first", "next"):
        proof = exchange(kid=kid, published=["first", "next"], changes={"iss": issuer})
        assert proof == signin.VerifiedIdentity(PROFILE_KEY, "human@example.org", "Human")


def test_unpublished_kid_rejected_even_when_signer_is_published(exchange):
    with pytest.raises(AuthError):
        exchange(kid="unpublished", signer="first", published=["first", "next"])


def test_google_keeps_signed_hosted_domain(exchange):
    assert exchange(changes={"hd": "example.org"}).hosted_domain == "example.org"


def test_google_accepts_string_verified_email(exchange):
    assert exchange(changes={"email_verified": "true"}).key == PROFILE_KEY
    with pytest.raises(signin.UnverifiedEmail):
        exchange(changes={"email_verified": False})


@pytest.mark.parametrize(("offset", "verified"), [(0, True), (-601, False), (60, False)])
def test_slack_mailbox_requires_fresh_signed_verification(exchange, offset, verified):
    proof = exchange("slack", changes={"date_email_verified": int(time.time()) + offset})
    assert proof.mailbox_verified is verified
    assert not exchange("slack").mailbox_verified
    assert not exchange("slack", changes={"date_email_verified": "yesterday"}).mailbox_verified


def test_slack_requires_boolean_verified_email(exchange):
    with pytest.raises(AuthError):
        exchange("slack", changes={"email_verified": "true"})


def test_slack_keys_are_scoped_to_the_verified_team(exchange):
    first = exchange("slack")
    second = exchange("slack", changes={"https://slack.com/team_id": "T2"}, omit=["name"])
    assert first.key.subject == second.key.subject == "user-1"
    assert first.key.provider == second.key.provider == "slack"
    assert first.key.issuer != second.key.issuer and second.name is None
    with pytest.raises(AuthError):
        exchange("slack", omit=["https://slack.com/team_id"])
    with pytest.raises(AuthError):
        exchange("slack", changes={"iss": GOOGLE})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"changes": {"nonce": "different"}},
        {"omit": ["nonce"]},
        {"changes": {"iss": "accounts.google.com.example"}},
        {"changes": {"aud": "unknown-client"}},
        {"changes": {"azp": "unknown-client"}},
        {"changes": {"aud": ["google-client", "other"]}},
        {"changes": {"exp": 1}},
        {"omit": ["exp"]},
        {"signer": "next"},
        {"published": ["next"]},
        {"algorithm": "RS512"},
        {"changes": {"email_verified": False}},
        {"changes": {"email_verified": "false"}},
        {"changes": {"email_verified": "True"}},
        {"changes": {"email_verified": 1}},
        {"omit": ["email"]},
        {"omit": ["sub"]},
    ],
)
def test_invalid_signed_profile_is_rejected(exchange, kwargs):
    with pytest.raises(AuthError):
        exchange(**kwargs)


def test_extra_untrusted_audience_is_rejected_even_with_matching_azp(exchange):
    assert exchange(changes={"aud": ["google-client"], "azp": "google-client"}).key == PROFILE_KEY
    with pytest.raises(AuthError):
        exchange(changes={"aud": ["google-client", "other"], "azp": "google-client"})


def test_provider_exchange_redacts_secrets(exchange, token_responses, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(AuthError) as exc:
        exchange(error=True)
    email = "redaction-check@example.org"
    assert exchange(changes={"email": email}).email == email
    failure, success = token_responses
    output = str(exc.value) + caplog.text
    for private in (failure["error"], "private-code", "g-secret", email, success["id_token"]):
        assert private not in output


@pytest.mark.parametrize("proof", ["state", "pending"])
def test_failed_auth_state_insert_redacts_parameters(head_store, config, monkeypatch, proof):
    # Force a primary-key collision on the second insert.
    monkeypatch.setattr(signin.secrets, "token_urlsafe", lambda size: "duplicate-id")
    with head_store.transaction() as db:
        start = signin.issue_state(db, config, "google", "signin")

    invite = "private-invite-code"
    email = "private-member@example.org"
    profile = signin.VerifiedIdentity(PROFILE_KEY, email, None)
    with pytest.raises(IntegrityError) as exc, head_store.transaction() as db:
        if proof == "state":
            signin.issue_state(db, config, "google", "signin", invite=invite)
        else:
            signin.issue_pending(db, config, profile, start.browser_cookie)

    rendered = "".join(traceback.format_exception(exc.value))
    assert "INSERT INTO auth_state" in rendered
    assert invite not in rendered
    assert email not in rendered


@pytest.mark.parametrize(
    "enabled,google,slack,expected",
    [
        (False, "", "", ()),
        (False, "is", "is", ()),
        (True, "is", "", ("google",)),
        (True, "", "is", ("slack",)),
        (True, "is", "is", ("google", "slack")),
        (True, "is", "i", ("google",)),
        (True, "s", "is", ("slack",)),
        (True, "i", "s", None),
    ],
)
def test_provider_settings(monkeypatch, enabled, google, slack, expected):
    for name, value in {
        "ENABLE_SIGNUP": str(enabled).lower(),
        "JWT_SECRET": "z" * 40,
        "ADMIN_TOKEN": "a",
        "GOOGLE_CLIENT_ID": "gid" if "i" in google else "",
        "GOOGLE_CLIENT_SECRET": "gsecret" if "s" in google else "",
        "SLACK_CLIENT_ID": "sid" if "i" in slack else "",
        "SLACK_CLIENT_SECRET": "ssecret" if "s" in slack else "",
    }.items():
        monkeypatch.setenv("MANTHANA_SERVER_" + name, value)
    if expected is None:
        with pytest.raises(ValueError):
            ServerConfig.from_env()
    else:
        assert ServerConfig.from_env().signin_providers == expected


def test_auth_references_are_purpose_bound(config):
    secret = config.jwt_secret
    record_id = "same-record"
    expires_at = int(time.time()) + 600
    state = sign_auth_reference(secret, "signin_state", record_id, expires_at)
    pending = sign_auth_reference(secret, "signin_pending", record_id, expires_at)

    assert verify_auth_reference(secret, "signin_state", state) == record_id
    assert verify_auth_reference(secret, "signin_pending", pending) == record_id
    with pytest.raises(AuthError):
        verify_auth_reference(secret, "signin_pending", state)
    with pytest.raises(AuthError):
        verify_auth_reference(secret, "signin_state", pending)


def test_bound_state_and_pending_proof(head_store, config):
    with head_store.transaction() as db:
        start = signin.issue_state(db, config, "google", "link", intended_uid="u", invite="code")
    args = dict(
        browser_cookie=start.browser_cookie, provider="google", operation="link", intended_uid="u"
    )
    for other, change in [
        (config, {"browser_cookie": "another"}),
        (config, {"operation": "signin"}),
        (config, {"provider": "slack"}),
        (config, {"intended_uid": "v"}),
        (replace(config, public_url="https://different.example"), {}),
    ]:
        with head_store.transaction() as db, pytest.raises(AuthError):
            signin.consume_state(db, other, start.token, **(args | change))
    with head_store.transaction() as db:
        state = signin.consume_state(db, config, start.token, **args)
        assert state.nonce == start.nonce and state.invite == "code"
        assert state.redirect_uri == f"{PUBLIC}/ui/auth/google/callback"
        with pytest.raises(AuthError):
            signin.consume_state(db, config, start.token, **args)
        profile = signin.VerifiedIdentity(PROFILE_KEY, "member@example.org", None)
        pending = signin.issue_pending(db, config, profile, start.browser_cookie)
        with pytest.raises(AuthError):
            signin.consume_pending(db, config, pending, "different")
        assert signin.consume_pending(db, config, pending, start.browser_cookie) == profile
        with pytest.raises(AuthError):
            signin.consume_pending(db, config, pending, start.browser_cookie)


def test_replay_race_has_one_winner(head_store, config):
    with head_store.transaction() as db:
        start = signin.issue_state(db, config, "google", "signin")
    barrier = Barrier(2, timeout=5)

    def callback():
        barrier.wait()
        try:
            with head_store.transaction() as db:
                signin.consume_state(
                    db,
                    config,
                    start.token,
                    browser_cookie=start.browser_cookie,
                    provider="google",
                    operation="signin",
                )
        except AuthError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(callback) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == [False, True]


def test_expiry_and_cleanup(head_store, config):
    now = int(time.time())
    with head_store.transaction() as db:
        state = signin.issue_state(db, config, "google", "signin")
        profile = signin.VerifiedIdentity(PROFILE_KEY, "member@example.org", None)
        pending = signin.issue_pending(db, config, profile, state.browser_cookie)
        deadlines = db.execute(text("SELECT expires_at FROM auth_state ORDER BY expires_at")).all()
        for (expires,), ttl in zip(deadlines, (600, 1800), strict=True):
            assert now + ttl <= expires <= int(time.time()) + ttl
        db.execute(text("UPDATE auth_state SET expires_at=1"))
        with pytest.raises(AuthError):
            signin.consume_pending(db, config, pending, state.browser_cookie)
        with pytest.raises(AuthError):
            signin.consume_state(
                db,
                config,
                state.token,
                browser_cookie=state.browser_cookie,
                provider="google",
                operation="signin",
            )
        signin.issue_state(db, config, "slack", "signin")
        assert db.execute(text("SELECT count(*) FROM auth_state")).scalar_one() == 1


def test_legacy_claim_binds_project_subject_and_is_removed_on_delete(head_store, config):
    head_store.create_org("alpha", "Alpha")
    with head_store.transaction() as db:
        claim = signin.issue_legacy_claim(db, config, "alpha", PROFILE_KEY, "engineer")
        for org, key in [("other", PROFILE_KEY), ("alpha", replace(PROFILE_KEY, subject="other"))]:
            with pytest.raises(AuthError):
                signin.consume_legacy_claim(db, config, claim, org, key)
        assert signin.consume_legacy_claim(db, config, claim, "alpha", PROFILE_KEY) == "engineer"
        with pytest.raises(AuthError):
            signin.consume_legacy_claim(db, config, claim, "alpha", PROFILE_KEY)
        outstanding = signin.issue_legacy_claim(db, config, "alpha", PROFILE_KEY, "engineer")
    head_store.delete_org("alpha")
    assert not head_store.create_org_if_absent("alpha", "New Alpha")
    with head_store.transaction() as db, pytest.raises(AuthError):
        signin.consume_legacy_claim(db, config, outstanding, "alpha", PROFILE_KEY)


def test_legacy_claim_expires_at_15_minutes(head_store, config, monkeypatch):
    head_store.create_org("alpha", "Alpha")
    issued_at = int(time.time())
    monkeypatch.setattr(time, "time", lambda: issued_at)
    with head_store.transaction() as db:
        first = signin.issue_legacy_claim(db, config, "alpha", PROFILE_KEY, "founder")
        second = signin.issue_legacy_claim(db, config, "alpha", PROFILE_KEY, "founder")
        monkeypatch.setattr(time, "time", lambda: issued_at + 899)
        assert signin.consume_legacy_claim(db, config, first, "alpha", PROFILE_KEY) == "founder"
        monkeypatch.setattr(time, "time", lambda: issued_at + 900)
        with pytest.raises(AuthError):
            signin.consume_legacy_claim(db, config, second, "alpha", PROFILE_KEY)


def test_previous_revision_repeated_upgrade_and_legacy_gate(legacy_db, config):
    migrate(legacy_db, "0003_users")
    for _ in range(2):
        assert migrate(legacy_db, "0004_auth_state") == "0004_auth_state"
    with ServerStore(legacy_db).transaction() as db, pytest.raises(AuthError):
        signin.issue_state(db, config, "google", "signin")


def test_head_requires_auth_state_table(head_store):
    with head_store.engine.begin() as db:
        db.exec_driver_sql("DROP TABLE auth_state")
    with pytest.raises(SchemaMismatch):
        require_head(head_store.engine)


def test_auth_state_bounds_and_restores_caller_lock_timeout(db_engine):
    if db_engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL transaction-local lock timeout")
    migrate(db_engine, "0003_users")
    observed = []
    with db_engine.begin() as db:
        db.exec_driver_sql("SET LOCAL lock_timeout = '17s'")

        @event.listens_for(db, "before_cursor_execute")
        def capture_timeout(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("CREATE TABLE") and "auth_state" in statement:
                observed.append(conn.exec_driver_sql("SHOW lock_timeout").scalar_one())

        upgrade_connection(db, "0004_auth_state")
        assert observed == ["5s"]
        assert db.exec_driver_sql("SHOW lock_timeout").scalar_one() == "17s"
