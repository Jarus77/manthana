"""Rooms and threads inside a project: live membership decides every read and post.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from manthana.server import ServerConfig, ServerStore, signin
from manthana.server.auth import issue_engineer_token, issue_user_session
from manthana.server.collaboration import (
    backfill_rooms,
    can_deliver_to_thread,
    create_thread,
    grant_creator_room,
    grant_operator_room,
    require_room,
    require_thread,
    set_room_member,
)
from manthana.server.directory import activate_foundation
from manthana.server.identity import GOOGLE_ISSUER, IdentityKey, find_user, provision_named_seat
from manthana.server.migrations.runner import migrate
from manthana.server.permissions import Principal, require_project, resolve_principal
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

CONFIG = ServerConfig(jwt_secret="s" * 40, admin_token="operator-test-secret")


def seat(store: ServerStore, org: str, uid: str, role: str = "engineer") -> Principal:
    with store.transaction() as db:
        user = provision_named_seat(db, org, uid, role)
        token = issue_user_session(CONFIG.jwt_secret, user_id=uid, org_id=org, role=role,
                                   incarnation=user.incarnation, expires_days=1)
    return resolve_principal(store, CONFIG, credential=token, ingress="console")


def project(store: ServerStore, org: str = "one", rooms: tuple[str, ...] = ("core", "ops")):
    store.create_org(org, org.title())
    for room in rooms:
        store.create_team(room, org, room.title())


def grant(store: ServerStore, founder: Principal, room: str, *uids: str, present=True) -> None:
    assert founder.org_id
    with store.transaction() as db:
        for uid in uids:
            set_room_member(db, founder, founder.org_id, room, uid, present)


def denied(fn, *args, status: int = 404, **kwargs) -> None:
    with pytest.raises(HTTPException) as exc:
        fn(*args, **kwargs)
    assert exc.value.status_code == status


def room_grants(store: ServerStore) -> set[tuple[str, str, str]]:
    with store.transaction() as db:
        return {tuple(r) for r in db.execute(text(
            "SELECT org_id, room_id, user_id FROM room_memberships"
        ))}


@pytest.fixture
def team(head_store: ServerStore):
    project(head_store)
    founder = seat(head_store, "one", "founder", "founder")
    a, b, outsider = (seat(head_store, "one", uid) for uid in ("a", "b", "outsider"))
    grant(head_store, founder, "core", "a", "b")
    return head_store, founder, a, b, outsider


def test_room_members_share_threads_and_outsiders_see_nothing(team) -> None:
    store, founder, a, b, outsider = team
    with store.transaction() as db:
        shared = create_thread(db, a, "one", "core", title="Deploy plan", visibility="shared")
    with store.transaction() as db:
        require_room(db, b, "one", "core")
        assert require_thread(db, b, "one", "core", shared).title == "Deploy plan"
        denied(require_room, db, outsider, "one", "core")
        denied(require_thread, db, outsider, "one", "core", shared)
        # Managing rooms is not reading them: the founder has no bypass.
        denied(require_room, db, founder, "one", "core")
        denied(require_thread, db, founder, "one", "core", shared)
        denied(create_thread, db, outsider, "one", "core", title="x")
        denied(require_room, db, a, "one", "ops")


def test_private_thread_is_hidden_from_everyone_but_its_owner(team) -> None:
    store, founder, a, b, _ = team
    grant(store, founder, "core", "founder")
    with store.transaction() as db:
        private = create_thread(db, a, "one", "core", title="Draft")
    with store.transaction() as db:
        require_thread(db, a, "one", "core", private)
        denied(require_thread, db, b, "one", "core", private)
        denied(require_thread, db, founder, "one", "core", private)
        denied(require_thread, db, a, "one", "ops", private)  # right ID, wrong room


def test_second_project_with_identical_ids_stays_separate(team) -> None:
    store, _, a, _, _ = team
    project(store, "two")
    founder_two = seat(store, "two", "founder", "founder")
    a_two = seat(store, "two", "a")  # the same person, a second project
    with store.transaction() as db:
        thread = create_thread(db, a, "one", "core", title="One only", visibility="shared")
    with store.transaction() as db:
        denied(require_room, db, a_two, "two", "core")
        denied(require_thread, db, a_two, "two", "core", thread)
        denied(require_thread, db, a, "two", "core", thread)  # session belongs to project one
    grant(store, founder_two, "core", "a")
    with store.transaction() as db:
        require_room(db, a_two, "two", "core")
        denied(require_thread, db, a_two, "two", "core", thread)
    assert ("two", "core", "a") in room_grants(store) and ("one", "core", "a") in room_grants(store)


def test_only_a_founder_assigns_and_only_members_of_the_same_project(team) -> None:
    store, founder, a, _, _ = team
    project(store, "two")
    seat(store, "two", "stranger")
    with store.transaction() as db:
        denied(set_room_member, db, founder, "one", "core", "stranger", True)
        denied(set_room_member, db, founder, "one", "missing-room", "a", True)
        denied(set_room_member, db, a, "one", "ops", "a", True, status=403)  # no self-add
    with store.transaction() as db:
        audit = db.execute(text(
            "SELECT count(*) FROM project_audit WHERE action='room.manage' AND outcome='allow'"
        )).scalar_one()
    assert audit == 2  # the fixture's two grants
    assert ("one", "ops", "a") not in room_grants(store)


def test_removing_a_grant_or_membership_revokes_access_but_keeps_history(team) -> None:
    store, founder, a, b, _ = team
    with store.transaction() as db:
        thread = create_thread(db, a, "one", "core", title="Incident", visibility="shared")
        assert can_deliver_to_thread(db, a, "one", "core", thread)
    grant(store, founder, "core", "b", present=False)
    with store.transaction() as db:
        denied(require_thread, db, b, "one", "core", thread)
        db.execute(text("DELETE FROM users WHERE id='a'"))  # the author's final account
    seat(store, "one", "c")
    grant(store, founder, "core", "c")
    c = resolve_principal(store, CONFIG, credential=issue_user_session(
        CONFIG.jwt_secret, user_id="c", org_id="one", role="engineer", expires_days=1,
        incarnation=_incarnation(store, "c")), ingress="console")
    with store.transaction() as db:
        kept = require_thread(db, c, "one", "core", thread)
        assert kept.owner_user_id == "a"  # provenance, not a live entitlement
        assert not can_deliver_to_thread(db, a, "one", "core", thread)
    assert ("one", "core", "a") not in room_grants(store)


def _incarnation(store: ServerStore, uid: str) -> str | None:
    with store.transaction() as db:
        return db.execute(text("SELECT incarnation FROM users WHERE id=:u"), {"u": uid}).scalar()


def test_publisher_and_reader_are_checked_separately(team) -> None:
    store, founder, a, b, _ = team
    with store.transaction() as db:
        thread = create_thread(db, a, "one", "core", title="Answers", visibility="shared")
    grant(store, founder, "core", "a", present=False)
    with store.transaction() as db:
        assert not can_deliver_to_thread(db, a, "one", "core", thread)  # asker lost the room
        require_thread(db, b, "one", "core", thread)  # the reader still may read history
        assert can_deliver_to_thread(db, b, "one", "core", thread)


def test_wiki_stays_project_wide_with_zero_room_grants(team) -> None:
    store, _, _, _, outsider = team
    with store.transaction() as db:
        require_project(db, outsider, "one", action="wiki.read")
        require_project(db, outsider, "one", action="wiki.teach")


def test_legacy_tokens_never_reach_rooms(team) -> None:
    store = team[0]
    legacy = resolve_principal(store, CONFIG, ingress="console",
                               credential=issue_engineer_token(CONFIG.jwt_secret, org_id="one",
                                                               actor="a@x.com"))
    with store.transaction() as db:
        denied(require_room, db, legacy, "one", "core")
        denied(create_thread, db, legacy, "one", "core", title="x")


@pytest.mark.parametrize(("title", "visibility"), [("", "shared"), (" ", "private"),
                                                   ("x" * 201, "shared"), ("ok", "public")])
def test_thread_input_is_validated(team, title: str, visibility: str) -> None:
    store, _, a, _, _ = team
    with store.transaction() as db, pytest.raises(ValueError):
        create_thread(db, a, "one", "core", title=title, visibility=visibility)


def test_backfill_grants_only_from_a_verified_capture_link(head_store: ServerStore) -> None:
    project(head_store, "one", ("core", "core-2"))
    for uid in ("linked", "unlinked"):
        seat(head_store, "one", uid)
    head_store.upsert_actor("linked@x.com", "one", "core-2")
    with head_store.transaction() as db:
        db.execute(text("UPDATE project_memberships SET capture_actor_id='linked@x.com' "
                        "WHERE user_id='linked'"))
        assert backfill_rooms(db.connection()) == 1
        assert backfill_rooms(db.connection()) == 0
    assert room_grants(head_store) == {("one", "core-2", "linked")}


def _legacy_with_repeated_team_names(legacy_db) -> ServerStore:
    with legacy_db.begin() as db:
        db.exec_driver_sql("INSERT INTO team VALUES ('legacy-team-2', 'legacy-org', 'Engineering')")
        db.exec_driver_sql("INSERT INTO actor VALUES ('founder@example.org', 'legacy-org', "
                           "'legacy-team-2', NULL)")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    activate_foundation(store)
    return store


def test_upgrade_grants_no_historical_room(legacy_db) -> None:
    store = _legacy_with_repeated_team_names(legacy_db)
    with store.transaction() as db:
        teams = set(db.execute(text("SELECT id, name FROM project_team")).tuples())
        assert find_user(db, IdentityKey("google", GOOGLE_ISSUER, "legacy-founder"))
    assert {("legacy-team", "Engineering"), ("legacy-team-2", "Engineering")} <= teams
    # The legacy actor shares the founder's email, but email alone is not a verified subject.
    assert room_grants(store) == set()


def _profile(subject: str, email: str) -> signin.VerifiedIdentity:
    return signin.VerifiedIdentity(IdentityKey("google", GOOGLE_ISSUER, subject), email, "P")


def test_later_verified_invite_grants_exactly_its_room(legacy_db) -> None:
    store = _legacy_with_repeated_team_names(legacy_db)
    expiry = datetime.now(UTC) + timedelta(days=1)
    store.create_invite("team-2", org_id="legacy-org", team_id="legacy-team-2", uses=5,
                        expires_at=expiry)
    with store.transaction() as db:  # an invite whose team was never registered
        db.execute(text("INSERT INTO invite VALUES ('ghost', 'legacy-org', 'ghost-team', NULL, 5, "
                        ":exp, :exp, NULL)"), {"exp": expiry.isoformat()})
    with store.transaction() as db:
        session = signin.finish_signin(db, _profile("legacy-founder", "founder@example.org"),
                                       invite="team-2")
        assert isinstance(session, signin.ActiveSession) and session.role == "founder"
        founder = session.user_id
    with store.transaction() as db:
        newcomer = signin.finish_signin(db, _profile("new", "new@example.org"), invite="ghost")
        assert isinstance(newcomer, signin.ActiveSession)
        label = db.execute(text("SELECT name FROM project_team WHERE id='ghost-team'")).scalar()
    assert label == "ghost-team"
    assert room_grants(store) == {("legacy-org", "legacy-team-2", founder),
                                  ("legacy-org", "ghost-team", newcomer.user_id)}
    invite = store.get_invite("team-2")
    assert invite is not None and invite.uses_left == 5  # a returning member uses no seat


def test_creator_grant_needs_the_provisioned_room_and_a_first_founder(team) -> None:
    store = team[0]
    with store.transaction() as db:
        for org, room, uid in (("one", "core", "a"), ("one", "ops", "founder"),
                               ("one", "core", "founder")):
            with pytest.raises(ValueError):
                grant_creator_room(db, org, room, uid)


def test_operator_grant_requires_existing_room_and_member(team) -> None:
    store = team[0]
    with store.transaction() as db:
        assert grant_operator_room(db, "one", "ops", "outsider") is True
        assert grant_operator_room(db, "one", "ops", "outsider") is False
        for room, uid in (("missing", "a"), ("ops", "nobody")):
            with pytest.raises(ValueError):
                grant_operator_room(db, "one", room, uid)


def test_room_removal_waits_for_an_in_flight_reader(team) -> None:
    store, founder, _, b, _ = team
    if store.engine.dialect.name != "postgresql":
        pytest.skip("SQLite serializes writers for the whole database")
    with store.transaction() as db:
        require_room(db, b, "one", "core")

        def remove() -> None:
            with store.transaction() as other:
                other.execute(text("SET LOCAL lock_timeout = '300ms'"))
                other.execute(text("DELETE FROM room_memberships WHERE user_id='b'"))

        with ThreadPoolExecutor(1) as pool, pytest.raises(DBAPIError):
            pool.submit(remove).result()
    grant(store, founder, "core", "b", present=False)
    with store.transaction() as db:
        denied(require_room, db, b, "one", "core")


def test_named_creation_grants_the_room_but_domain_join_does_not(head_store, monkeypatch) -> None:
    from test_provider_signin import API, browser, claims, login

    client, _ = browser(head_store, monkeypatch, hosted_domain="acme.test")
    assert login(client, "F", "f@acme.test", provider="google") == "/signup/choose"
    assert client.post(f"{API}/create", json={"org_name": "Acme"}).status_code == 200
    founder = claims(client)["uid"]
    joiner, _ = browser(head_store, monkeypatch, hosted_domain="acme.test")
    assert login(joiner, "J", "j@acme.test", provider="google") == "/signup/choose"
    assert joiner.post(f"{API}/join", json={"org_id": "acme"}).status_code == 200
    assert claims(joiner)["uid"] != founder
    assert room_grants(head_store) == {("acme", "acme-core", founder)}
