"""What the web client needs to draw sign-in, linking and editing controls honestly.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import pytest
from auth_helpers import named_member_token
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.auth import issue_engineer_token
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore
from manthana.server.ui import COOKIE

_SECRET = "s" * 48
API = "/ui/api/wiki"


def _client(store: ServerStore | None = None, **kw: object) -> tuple[TestClient, ServerStore]:
    config = ServerConfig(jwt_secret=_SECRET, admin_token="adm", **kw)  # type: ignore[arg-type]
    store = store or ServerStore.open("sqlite://")
    app = create_app(config, store, InMemoryObjectStore(), ScriptedProvider([]))
    return TestClient(app, headers={"Origin": config.public_url}), store


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"google_client_id": "g", "google_client_secret": "gs"}, ["google"]),
        ({"slack_client_id": "s", "slack_client_secret": "ss"}, ["slack"]),
        ({"google_client_id": "g", "google_client_secret": "gs",
          "slack_client_id": "s", "slack_client_secret": "ss"}, ["google", "slack"]),
    ],
)
def test_public_config_lists_only_configured_providers(settings, expected) -> None:
    client, _ = _client(enable_self_serve_signup=True, **settings)
    body = client.get("/ui/api/config").json()
    assert body["signup_enabled"] is True
    assert body["providers"] == expected


def test_disabled_signup_offers_no_providers() -> None:
    client, _ = _client(enable_self_serve_signup=False,
                        google_client_id="g", google_client_secret="gs")
    assert client.get("/ui/api/config").json() == {"signup_enabled": False, "providers": []}


def test_named_founder_can_teach_manage_and_link() -> None:
    client, store = _client()
    store.create_org("o1", "O1")
    client.cookies.set(COOKIE, named_member_token(store, _SECRET, "o1", "u-founder", "founder"))
    me = client.get(f"{API}/me").json()
    assert me["can_teach"] is True and me["can_manage"] is True and me["can_link"] is True


def test_named_engineer_can_teach_but_not_manage() -> None:
    client, store = _client()
    store.create_org("o1", "O1")
    client.cookies.set(COOKIE, named_member_token(store, _SECRET, "o1", "u-eng", "engineer"))
    me = client.get(f"{API}/me").json()
    assert me["can_teach"] is True and me["can_manage"] is False and me["can_link"] is True


def test_legacy_token_reads_but_cannot_write_or_link() -> None:
    client, store = _client()
    store.create_org("o1", "O1")
    client.cookies.set(COOKIE, issue_engineer_token(_SECRET, org_id="o1", actor="e@x.com"))
    me = client.get(f"{API}/me").json()
    assert me["can_teach"] is False and me["can_manage"] is False and me["can_link"] is False


def test_token_login_still_works_for_offline_self_host() -> None:
    client, _ = _client()
    resp = client.post(f"{API}/login", json={"token": "adm"})
    assert resp.status_code == 200 and resp.json()["role"] == "admin"
