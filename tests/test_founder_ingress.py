"""Current project authority on founder REST and MCP requests.

SPDX-License-Identifier: AGPL-3.0-or-later
"""
from unittest.mock import Mock

import pytest
from auth_helpers import named_member_token
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, create_app
from manthana.server import app as app_module
from manthana.server.auth import issue_founder_token
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import ProjectAuditRow
from sqlmodel import select

SECRET = "f" * 40


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def ingress(head_store):
    head_store.create_org("one", "One")
    head_store.create_org("two", "Two")
    founder = named_member_token(head_store, SECRET, "one", "first", "founder")
    engineer = named_member_token(head_store, SECRET, "one", "second", "engineer")
    provider = ScriptedProvider([])
    config = ServerConfig(jwt_secret=SECRET, admin_token="adm")
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), provider))
    return client, provider, founder, engineer


@pytest.mark.parametrize(("route", "fields", "retrieval"), [
    ("query", {"query": "sensitive question"}, "run_query"),
    ("ask", {"query": "sensitive question"}, "ask"),
    ("topics", None, "team_topics"),
    ("thread", {"session_id": "sensitive session"}, "thread"),
    ("drill", {"compaction_id": "sensitive compaction"}, "get_raw_key"),
    ("digest", None, "build_weekly_digest"),
    ("audit", None, "list_founder_audit"),
])
def test_founder_reads_check_project_before_retrieval(
    ingress, head_store, monkeypatch, route, fields, retrieval,
):
    client, provider, founder, engineer = ingress
    target = head_store if route in {"drill", "audit"} else app_module
    lookup = Mock(wraps=getattr(target, retrieval))
    monkeypatch.setattr(target, retrieval, lookup)

    def read(token, org):
        path = "/v1/founder/" + route
        if fields is None:
            return client.get(path, params={"org_id": org}, headers=bearer(token))
        return client.post(path, json={"org_id": org, **fields}, headers=bearer(token))

    assert read(founder, "two").status_code == 403
    assert read(engineer, "one").status_code == 403
    lookup.assert_not_called()
    assert not provider.calls and not head_store.list_founder_audit("one")
    lookup.reset_mock()
    assert read(founder, "one").status_code == 200
    lookup.assert_called_once()
    legacy = issue_founder_token(SECRET, org_id="one")
    assert read(legacy, "one").status_code == 200
    lookup.reset_mock()
    assert read(legacy, "two").status_code == 403
    lookup.assert_not_called()
    with head_store.transaction() as db:
        rows = db.exec(select(ProjectAuditRow)).all()
        assert all(r.org_id == "one" and "sensitive" not in str(r.model_dump()) for r in rows)
        grants = {(r.user_id, r.grant_ref, r.outcome) for r in rows if r.action == "oversight.read"}
        assert ("first", head_store.token_fingerprint(founder), "allow") in grants
        assert ("second", head_store.token_fingerprint(engineer), "deny") in grants
        assert (None, head_store.token_fingerprint(legacy), "allow") in grants


def test_management_uses_named_founder_and_redacts_legacy_invite_list(ingress, head_store):
    client, _, founder, engineer = ingress
    legacy = issue_founder_token(SECRET, org_id="one")
    body = {"org_id": "one", "actor": "sensitive actor"}
    path = "/v1/founder/invites"
    code = client.post(path, json=body, headers=bearer(founder)).json()["code"]
    for token in (legacy, engineer):
        for endpoint in (path, path + "/revoke", "/v1/engineer-tokens"):
            assert client.post(endpoint, json={**body, "code": code},
                               headers=bearer(token)).status_code == 403
    result = client.get(path, params={"org_id": "one"}, headers=bearer(legacy))
    assert result.status_code == 200 and len(result.json()["invites"]) == 1
    assert code not in result.text
    for endpoint in ("/v1/engineer-tokens", path + "/revoke"):
        assert client.post(endpoint, json={**body, "code": code},
                           headers=bearer(founder)).status_code == 200
    with head_store.transaction() as db:
        rows = db.exec(select(ProjectAuditRow).where(ProjectAuditRow.action == "members.manage"))
        records = list(rows)
        assert sum(r.user_id == "first" and r.outcome == "allow" for r in records) == 3
        assert sum(r.outcome == "deny" for r in records) == 6
        assert all(code not in str(r.model_dump()) and "sensitive" not in str(r.model_dump())
                   for r in records)
