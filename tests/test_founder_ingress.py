"""Current project authority on founder REST and MCP requests.

SPDX-License-Identifier: AGPL-3.0-or-later
"""
import io
import urllib.error
import urllib.request
from email.message import Message
from unittest.mock import Mock

import pytest
from auth_helpers import named_member_token
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, create_app
from manthana.server import app as app_module
from manthana.server.auth import issue_founder_token
from manthana.server.llm import OpenAICompatibleProvider, ResilientProvider, ScriptedProvider
from manthana.server.metering import month_key
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import ProjectAuditRow, ProjectMembershipRow
from sqlalchemy import event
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


@pytest.mark.parametrize("route", ["query", "ask", "digest"])
def test_removal_during_filter_stops_retrieval_and_model(ingress, head_store, monkeypatch, route):
    client, provider, founder, _ = ingress

    def remove_member(prompt):
        with head_store.transaction() as db:
            db.delete(db.get_one(ProjectMembershipRow, ("one", "first")))
        return "{}"

    complete = Mock(side_effect=remove_member)
    monkeypatch.setattr(provider, "complete", complete)
    reads = []

    @event.listens_for(head_store.engine, "before_cursor_execute")
    def track_content_reads(conn, cursor, statement, parameters, context, executemany):
        if "FROM released_compaction " in statement or "FROM knowledge_note " in statement:
            reads.append(statement)

    path = "/v1/founder/" + route
    if route == "digest":
        response = client.get(path, params={"org_id": "one"}, headers=bearer(founder))
    else:
        response = client.post(path, json={"org_id": "one", "query": "why?"},
                               headers=bearer(founder))
    assert response.status_code == 403
    complete.assert_called_once()
    assert not reads
    with head_store.transaction() as db:
        assert sorted(r.outcome for r in db.exec(select(ProjectAuditRow))) == ["allow", "deny"]


def test_quota_exhausted_query_records_named_founder_at_admission(ingress, head_store):
    client, provider, founder, _ = ingress
    head_store.set_org_quota("one", 1)
    head_store.add_llm_usage("one", month_key(), input_tokens=0, output_tokens=0, est_cost_usd=1)
    response = client.post("/v1/founder/query", json={"org_id": "one", "query": "why?"},
                           headers=bearer(founder))
    assert response.status_code == 429
    assert not provider.calls
    with head_store.transaction() as db:
        row = db.exec(select(ProjectAuditRow)).one()
        assert (row.org_id, row.user_id, row.grant_ref) == (
            "one", "first", head_store.token_fingerprint(founder),
        )
        assert (row.ingress, row.action, row.outcome) == ("rest", "oversight.read", "allow")


def test_revocation_during_provider_backoff_stops_retry(ingress, head_store, monkeypatch):
    _, provider, founder, _ = ingress

    class RateLimitError(Exception):
        pass

    complete = Mock(side_effect=RateLimitError())
    monkeypatch.setattr(provider, "complete", complete)
    retrying = ResilientProvider(provider, sleep=lambda _: head_store.revoke_token(founder))
    config = ServerConfig(jwt_secret=SECRET, admin_token="adm")
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), retrying))
    response = client.post("/v1/founder/query", json={"org_id": "one", "query": "why?"},
                           headers=bearer(founder))
    assert response.status_code == 401
    complete.assert_called_once()


@pytest.mark.parametrize("wrapped", [True, False], ids=["resilient", "direct"])
def test_revocation_during_model_post_stops_parameter_fallback(
    ingress, head_store, monkeypatch, wrapped,
):
    _, _, founder, _ = ingress

    def reject_max_tokens(request, timeout):
        head_store.revoke_token(founder)
        raise urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", Message(), io.BytesIO(b"unsupported max_tokens"),
        )

    post = Mock(side_effect=reject_max_tokens)
    monkeypatch.setattr(urllib.request, "urlopen", post)
    provider = OpenAICompatibleProvider(model="m", api_key="k", base_url="https://model.test")
    config = ServerConfig(jwt_secret=SECRET, admin_token="adm")
    app = create_app(config, head_store, InMemoryObjectStore(),
                     ResilientProvider(provider) if wrapped else provider)
    with TestClient(app) as client:
        response = client.post("/v1/founder/query", json={"org_id": "one", "query": "why?"},
                               headers=bearer(founder))
    post.assert_called_once()
    assert response.status_code == 401
