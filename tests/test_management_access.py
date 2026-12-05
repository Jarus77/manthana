"""Management credentials, browser origins and atomic audit across both consoles."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from auth_helpers import named_founder_token, named_member_token
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.auth import issue_founder_token
from manthana.server.llm import ScriptedProvider
from manthana.server.migrations.runner import migrate
from manthana.server.storage import InMemoryObjectStore
from manthana.server.ui import COOKIE
from sqlalchemy import event, text
from test_human_identity import wait_for_lock_waiter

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
def provider():
    return ScriptedProvider([])


@pytest.fixture
def console(head_store, provider):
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
        create_app(config, head_store, InMemoryObjectStore(), provider),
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
        if role == "founder" and path == "/ui/api/console/invites?org_id=one":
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


def test_api_grant_stays_in_issuing_project(console, head_store):
    browser = login(console, head_store, "founder")
    named_member_token(head_store, SECRET, "two", "owner-one", "founder")
    token = post(console, TOKEN).json()["token"]
    grants = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert grants.pop("purpose") == "project_api"
    # Previously minted API tokens and browser cookies had identical claim shapes.
    old_token = jwt.encode(grants, SECRET, algorithm="HS256")
    for grant in (token, old_token):
        auth = {"Authorization": f"Bearer {grant}"}
        path = "/v1/founder/audit"
        assert console.get(path, params={"org_id": "one"}, headers=auth).status_code == 200
        assert console.get(path, params={"org_id": "two"}, headers=auth).status_code == 403
        console.cookies.set(COOKIE, grant)
        denied = post(console, TOKEN)
        assert denied.status_code == 401 and "token" not in denied.json()
        assert console.get("/ui/api/projects").status_code == 401
        denied = console.post("/ui/api/projects/two/select", json={})
        assert denied.status_code == 401 and COOKIE not in denied.cookies

    console.cookies.set(COOKIE, browser)
    choices = console.get("/ui/api/projects").json()["items"]
    assert {p["org_id"] for p in choices} == {"one", "two"}
    assert console.post("/ui/api/projects/two/select", json={}).status_code == 200


def test_html_engineer_denials_audited_before_redirect(console, head_store):
    login(console, head_store, "engineer")
    for route in ("/ui/invite", "/ui/invite/revoke", "/ui/engineer-token", "/ui/mine"):
        response = post(console, route)
        assert response.status_code == 303 and response.headers["location"] == "/ui/home"
    with head_store.transaction() as db:
        rows = db.execute(text(
            "SELECT org_id, user_id, action FROM project_audit WHERE outcome='deny'"
        )).all()
    assert sorted(rows) == [
        ("one", "engineer", "members.manage"),
        ("one", "engineer", "members.manage"),
        ("one", "engineer", "members.manage"),
        ("one", "engineer", "mine.start"),
    ]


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


@pytest.mark.parametrize("route", ["/ui/query", "/ui/logout"])
def test_foreign_origin_form_preserves_founder_state(console, head_store, provider, route):
    token = named_founder_token(head_store, SECRET, "one")
    assert console.post("/ui/api/wiki/login", json={"token": token}).status_code == 200
    cookie = console.cookies[COOKIE]
    response = console.post(
        route, data={"org_id": "one", "query": "what shipped?"},
        headers={"Origin": "https://sibling.example.org"},
    )
    assert response.status_code == 403
    assert head_store.list_founder_audit("one") == []
    assert provider.calls == [] and head_store.list_llm_usage("one") == []
    assert "set-cookie" not in response.headers and console.cookies[COOKIE] == cookie


def test_dev_proxy_invite_form_uses_browser_origin(head_store, monkeypatch):
    browser = "http://localhost:3000"
    upstream = "http://127.0.0.1:8000"
    monkeypatch.setenv("MANTHANA_SERVER_PUBLIC_URL", browser)
    monkeypatch.setenv("MANTHANA_SERVER_JWT_SECRET", SECRET)
    monkeypatch.setenv("MANTHANA_SERVER_ADMIN_TOKEN", "operator")
    config = ServerConfig.from_env()
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), ScriptedProvider([])),
                        base_url=upstream)
    head_store.create_org("one", "One")
    login(client, head_store, "founder")
    assert post(client, "/ui/invite", upstream).status_code == 403
    response = post(client, "/ui/invite", browser)
    assert response.status_code == 200 and "manthana setup mia_" in response.text
    assert len(head_store.list_invites("one")) == 1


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


def test_pre_activation_operator_cannot_invite_to_purged_project(legacy_db):
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    config = ServerConfig(jwt_secret=SECRET, admin_token="operator", public_url=ORIGIN)
    client = TestClient(create_app(config, store, InMemoryObjectStore(), ScriptedProvider([])))
    client.cookies.set(COOKIE, "operator")
    path = "/ui/api/console/invites"
    org = {"org_id": "legacy-org"}
    if legacy_db.dialect.name == "postgresql":
        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.transaction() as purging:
                store.delete_org("legacy-org", db=purging)
                submitted = pool.submit(client.post, path, json=org)
                wait_for_lock_waiter(purging, submitted)
            response = submitted.result(timeout=5)
    else:
        store.delete_org("legacy-org")
        response = client.post(path, json=org)
    assert response.status_code == 404
    assert store.list_invites("legacy-org") == []


@pytest.mark.parametrize("surface", ["html", "json", "v0.7.9"])
@pytest.mark.parametrize("role", ["founder", "operator"])
def test_revoke_listed_legacy_invite(legacy_db, surface, role):
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    config = ServerConfig(jwt_secret=SECRET, admin_token="operator", public_url=ORIGIN)
    client = TestClient(create_app(config, store, InMemoryObjectStore(), ScriptedProvider([])),
                        follow_redirects=False)
    shared = issue_founder_token(SECRET, org_id="legacy-org")
    client.cookies.set(COOKIE, shared if role == "founder" else "operator")
    org = {"org_id": "legacy-org"}
    field = "code" if surface == "v0.7.9" else "revoke_id"
    if surface == "html":
        listed = client.get("/ui")
        [handle] = re.findall(r"name='revoke_id' value='([^']+)'", listed.text)
    else:
        listed = client.get("/ui/api/console/invites", params=org)
        [item] = listed.json()["invites"]
        handle = item[field]
    assert "legacy-invite" not in listed.text
    assert store.get_invite(handle) is None
    assert client.post("/v1/enroll", json={"code": handle}).status_code == 400
    store.create_org("other", "Other")
    client.cookies.set(COOKIE, issue_founder_token(SECRET, org_id="other"))
    denied = client.post("/ui/api/console/invites/revoke", json={**org, field: handle})
    assert denied.status_code == 404
    assert store.get_invite("legacy-invite") is not None

    client.cookies.set(COOKIE, shared if role == "founder" else "operator")
    body = {**org, field: handle}
    if surface == "html":
        response = client.post("/ui/invite/revoke", data=body, headers={"Origin": ORIGIN})
        assert response.status_code == 303
    else:
        response = client.post("/ui/api/console/invites/revoke", json=body)
        assert response.status_code == 200 and response.json()["revoked"] == handle
    assert "legacy-invite" not in response.text
    assert store.get_invite("legacy-invite") is None


def test_legacy_promotion_waits_for_identity_before_org(legacy_db):
    if legacy_db.dialect.name != "postgresql":
        pytest.skip("PostgreSQL table and row locks")
    migrate(legacy_db)
    store = ServerStore(legacy_db)
    store.upsert_identity("google:dev", org_id="legacy-org", role="engineer", email="dev@test.org")
    config = ServerConfig(jwt_secret=SECRET, admin_token="operator", public_url=ORIGIN)
    client = TestClient(create_app(config, store, InMemoryObjectStore(), ScriptedProvider([])))
    client.cookies.set(COOKIE, issue_founder_token(SECRET, org_id="legacy-org"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with legacy_db.begin() as purging:
            purging.exec_driver_sql("LOCK TABLE identity IN SHARE ROW EXCLUSIVE MODE")
            promotion = pool.submit(client.post, "/ui/api/console/members/promote",
                                    json={"identity_id": "google:dev"})
            wait_for_lock_waiter(purging, promotion)
            purging.exec_driver_sql("SELECT id FROM org WHERE id='legacy-org' FOR UPDATE NOWAIT")
        assert promotion.result(timeout=5).status_code == 200
    member = store.get_identity("google:dev", org_id="legacy-org")
    assert member is not None and member.role == "founder"


def test_html_engineer_token_validation_uses_console_error_page(console, head_store):
    login(console, head_store, "founder")
    response = console.post(
        "/ui/engineer-token", data={"org_id": "one", "actor": " "}, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("text/html")
    assert "An engineer email is required" in response.text
