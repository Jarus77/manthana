"""Management credentials, browser origins and atomic audit across both consoles."""

from datetime import UTC, datetime, timedelta

import jwt
import pytest
from auth_helpers import named_founder_token, named_member_token
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, create_app
from manthana.server.auth import issue_founder_token
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore
from manthana.server.ui import COOKIE
from sqlalchemy import event, text

ORIGIN = "https://app.example.org"
WELCOME = "/ui/api/signup/welcome"
SECRET = "s" * 40
HTML = ["/ui/invite", "/ui/invite/revoke", "/ui/engineer-token", "/ui/members/promote", "/ui/mine"]
JSON = [
    "/ui/api/console/" + route
    for route in ("invites", "invites/revoke", "engineer-token", "members/promote", "mine")
]
TOKEN = "/ui/api/signup/api-token"


@pytest.fixture
def console(head_store):
    config = ServerConfig(
        jwt_secret=SECRET,
        admin_token="operator",
        public_url="https://APP.example.org:443",
        enable_self_serve_signup=True,
        google_client_id="id",
        google_client_secret="secret",
    )
    for org in ("one", "two"):
        head_store.create_org(org, org)
        head_store.create_team(org + "-team", org, "Team")
        head_store.upsert_identity(
            "google:" + org + "-dev", org_id=org, role="engineer", email=org + "@test.org"
        )
    return TestClient(
        create_app(config, head_store, InMemoryObjectStore(), ScriptedProvider([])),
        base_url=ORIGIN,
        follow_redirects=False,
    )


def login(client, store, role):
    if role == "operator":
        token = "operator"
    elif role == "legacy":
        token = issue_founder_token(SECRET, org_id="one")
    elif role == "engineer":
        token = named_member_token(store, SECRET, "one", "engineer", "engineer")
    else:
        token = named_founder_token(store, SECRET, "two" if role == "foreign" else "one")
    client.cookies.set(COOKIE, token)
    return token


def seed_invite(store, org, code):
    store.create_invite(
        code,
        org_id=org,
        team_id=org + "-team",
        uses=3,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )


def post(client, route, origin=ORIGIN):
    body = {"org_id": "one", "actor": "dev", "identity_id": "google:one-dev", "code": "one-secret"}
    headers = {"Origin": origin} if origin else {}
    if route in HTML:
        return client.post(route, data=body, headers=headers)
    return client.post(route, json=body, headers=headers)


@pytest.mark.parametrize("role", ["founder", "foreign", "operator", "legacy", "engineer"])
def test_management_writes(console, head_store, role):
    login(console, head_store, role)
    for route in [*HTML, *JSON, WELCOME, TOKEN]:
        seed_invite(head_store, "one", "one-secret")
        response = post(console, route)
        if role in ("operator", "legacy", "engineer"):
            if response.status_code == 303:
                assert response.headers["location"] in ("/ui/login", "/ui/home")
            else:
                assert response.status_code in (400, 401, 403), route
            assert head_store.get_invite("one-secret") is not None
        elif role == "foreign" and route.endswith("promote"):
            assert response.status_code == 404
        else:
            assert response.status_code in (200, 303), route
            if role == "foreign":
                assert head_store.get_invite("one-secret") is not None
                assert "one-secret" not in response.text or route.endswith("revoke")
    with head_store.transaction() as db:
        rows = db.execute(text("SELECT org_id,user_id FROM project_audit WHERE outcome='allow'"))
        actual = [(r.org_id, r.user_id) for r in rows]
    org = "two" if role == "foreign" else "one"
    if role in ("founder", "foreign"):
        assert actual and set(actual) == {(org, "owner-" + org)}
        assert len(actual) == (12 if role == "founder" else 10)
    else:
        assert not actual
    if role != "founder":
        assert head_store.get_identity("google:one-dev", org_id="one").role == "engineer"
        assert [i.code for i in head_store.list_invites("one")] == ["one-secret"]


@pytest.mark.parametrize("role", ["founder", "foreign", "operator", "legacy", "engineer"])
def test_read_surfaces_do_not_grant_capture_access(console, head_store, role):
    login(console, head_store, role)
    seed_invite(head_store, "one", "one-secret")
    for path in ("/ui", "/ui/api/console/invites?org_id=one", "/ui/api/console/orgs", WELCOME):
        response = console.get(path)
        if path == WELCOME:
            assert response.status_code == {"engineer": 403, "operator": 400, "legacy": 403}.get(
                role, 200
            )
        elif role == "engineer":
            assert response.status_code == (303 if path == "/ui" else 403)
        else:
            assert response.status_code == 200
        if role == "founder" and path in ("/ui", "/ui/api/console/invites?org_id=one"):
            assert "one-secret" in response.text
        else:
            assert "one-secret" not in response.text, path
            assert "mia_" not in response.text
            assert "/join?code=" not in response.text


def test_welcome_only_provisions_on_explicit_post(console, head_store):
    login(console, head_store, "founder")
    metadata = console.get(WELCOME).json()
    assert metadata["org_name"] == "one"
    assert head_store.list_invites("one") == []
    assert "setup_line" not in metadata and "join_url" not in metadata
    first = post(console, WELCOME).json()
    assert first["setup_line"].startswith("manthana setup mia_")
    assert first == post(console, WELCOME).json()
    assert len(head_store.list_invites("one")) == 1


def test_api_token_has_independent_named_grant(console, head_store):
    cookie = login(console, head_store, "founder")
    grants = [
        jwt.decode(token, SECRET, algorithms=["HS256"])
        for token in (
            cookie,
            post(console, TOKEN).json()["token"],
            post(console, TOKEN).json()["token"],
        )
    ]
    assert {g["scope"] for g in grants} == {"user"}
    assert {g["uid"] for g in grants} == {"owner-one"}
    assert len({g["jti"] for g in grants}) == 3
    assert len({g["sid"] for g in grants}) == 3
    assert abs(grants[1]["exp"] - datetime.now(UTC).timestamp() - 365 * 86400) < 10


@pytest.mark.parametrize("origin", [None, "null", "https://sibling.example.org"])
def test_management_requires_browser_origin(console, head_store, origin):
    login(console, head_store, "founder")
    seed_invite(head_store, "one", "one-secret")
    for route in [*HTML, WELCOME]:
        assert post(console, route, origin).status_code == 403, route
    assert [i.code for i in head_store.list_invites("one")] == ["one-secret"]
    assert (
        console.post(WELCOME, data={"org_id": "one"}, headers={"Origin": ORIGIN}).status_code == 415
    )


@pytest.mark.parametrize("route", [HTML[0], JSON[0], WELCOME])
def test_invite_creation_rolls_back_if_audit_fails(console, head_store, route):
    login(console, head_store, "founder")

    def fail_audit(conn, cursor, statement, parameters, context, executemany):
        if statement.lower().startswith("insert into project_audit"):
            raise RuntimeError("audit unavailable")

    event.listen(head_store.engine, "before_cursor_execute", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            post(console, route)
    finally:
        event.remove(head_store.engine, "before_cursor_execute", fail_audit)
    assert head_store.list_invites("one") == []


def test_pre_activation_console_keeps_capture_invite_form(legacy_db):
    from manthana.server import ServerStore
    from manthana.server.migrations.runner import migrate

    migrate(legacy_db)
    store = ServerStore(legacy_db)
    config = ServerConfig(jwt_secret=SECRET, admin_token="operator", public_url=ORIGIN)
    client = TestClient(create_app(config, store, InMemoryObjectStore(), ScriptedProvider([])))
    shared = issue_founder_token(SECRET, org_id="legacy-org")
    for credential in (shared, "operator"):
        client.cookies.set(COOKIE, credential)
        page = client.get("/ui")
        assert page.status_code == 200
        assert "action='/ui/invite'" in page.text
        assert "legacy-invite" not in page.text
        created = client.post(
            "/ui/invite", data={"org_id": "legacy-org"}, headers={"Origin": ORIGIN}
        )
        assert created.status_code == 200 and "manthana setup mia_" in created.text
    with store.transaction() as db:
        assert db.execute(text("SELECT count(*) FROM project_audit")).scalar_one() == 0


def test_html_engineer_token_validation_uses_console_error_page(console, head_store):
    login(console, head_store, "founder")
    response = console.post(
        "/ui/engineer-token", data={"org_id": "one", "actor": " "}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("text/html")
    assert "An engineer email is required" in response.text
