"""Founder MCP gateway tool bodies — navigable, org-scoped, read-only.

Pure-function tests over ServerStore + InMemoryObjectStore (no MCP SDK, no network).

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from auth_helpers import named_founder_token
from fastapi.testclient import TestClient
from manthana.schemas import (
    EngineeringCompaction,
    FrictionCategory,
    FrictionPoint,
    Outcome,
    Surface,
)
from manthana.server import ServerConfig, ServerStore, create_app, founder_mcp
from manthana.server.auth import issue_founder_token
from manthana.server.founder_mcp import (
    available,
    tool_grep,
    tool_list_engineers,
    tool_list_projects,
    tool_list_sessions,
    tool_read_raw,
    tool_read_session,
    tool_search,
    tool_thread,
)
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import ProjectAuditRow, ProjectMembershipRow
from sqlmodel import select

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _comp(cid: str, actor: str, project: str, intent: str, sid: str | None = None):
    return EngineeringCompaction(
        id=cid,
        session_id=sid or cid,
        actor=actor,
        surface=Surface.claude_code,
        project=project,
        started_at=_T0,
        ended_at=_T0,
        duration_seconds=1.0,
        task_intent=intent,
        approach="a",
        outcome=Outcome.success,
        friction_points=[
            FrictionPoint(category=FrictionCategory.tool_error, description="flaky webhook")
        ],
        est_cost_usd=0.4,
        tier_used="sonnet",
        released=True,
    )


def _store():
    store = ServerStore.open("sqlite://")
    store.create_org("acme", "Acme")
    store.ingest_compaction(
        _comp("c1", "a@acme.dev", "checkout", "fix payment webhook retries"),
        org_id="acme", team_id="t1",
    )
    store.ingest_compaction(
        _comp("c2", "b@acme.dev", "pipeline", "backfill events partitioning"),
        org_id="acme", team_id="t1",
    )
    # a second slice of c1's session → a thread
    store.ingest_compaction(
        _comp("c1b", "a@acme.dev", "checkout", "retry webhook again", sid="c1"),
        org_id="acme", team_id="t1",
    )
    # another org's data — must never appear
    store.create_org("other", "Other")
    store.ingest_compaction(
        _comp("x1", "z@other.dev", "secret", "other org work"),
        org_id="other", team_id="t9",
    )
    return store


def test_list_sessions_scoped_and_filtered():
    store = _store()
    all_acme = tool_list_sessions(store, "acme")
    ids = {r["id"] for r in all_acme}
    assert ids == {"c1", "c2", "c1b"}
    assert "x1" not in ids  # cross-org invisible
    only_pipeline = tool_list_sessions(store, "acme", project="pipeline")
    assert {r["id"] for r in only_pipeline} == {"c2"}
    only_a = tool_list_sessions(store, "acme", engineer="a@acme.dev")
    assert {r["id"] for r in only_a} == {"c1", "c1b"}


def test_read_session_returns_full_digest_org_scoped():
    store = _store()
    doc = tool_read_session(store, "acme", "c1")
    assert doc is not None
    assert doc["task_intent"] == "fix payment webhook retries"
    assert doc["friction_points"][0]["description"] == "flaky webhook"
    # cross-org id is not readable through an acme scope
    assert tool_read_session(store, "acme", "x1") is None


def test_search_returns_only_org_results():
    store = _store()
    out = tool_search(store, "acme", "payment webhook problems", k=5)
    ids = {r["id"] for r in out["results"]}
    assert ids and ids <= {"c1", "c2", "c1b"}
    assert "x1" not in ids
    assert "coverage" in out


def test_read_raw_paginates_and_is_scoped():
    store = _store()
    obj = InMemoryObjectStore()
    raw = "\n".join(f'{{"seq": {i}, "role": "user", "content": "line {i}"}}' for i in range(5))
    obj.put("acme/t1/c1.jsonl", raw.encode())
    store.record_raw("c1", "acme", "acme/t1/c1.jsonl")
    turns = tool_read_raw(store, obj, "acme", "c1")
    assert len(turns) == 5 and turns[0]["seq"] == 0
    page = tool_read_raw(store, obj, "acme", "c1", start=1, end=3)
    assert [t["seq"] for t in page] == [1, 2]
    # no raw for c2 → empty, not an error
    assert tool_read_raw(store, obj, "acme", "c2") == []


def test_grep_scans_raw_and_reports_truncation():
    store = _store()
    obj = InMemoryObjectStore()
    obj.put(
        "acme/t1/c1.jsonl",
        b'{"seq":0,"role":"user","content":"the STRIPE_KEY handling"}\n'
        b'{"seq":1,"role":"assistant","content":"unrelated"}',
    )
    store.record_raw("c1", "acme", "acme/t1/c1.jsonl")
    out = tool_grep(store, obj, "acme", "stripe_key")
    assert len(out["hits"]) == 1
    assert out["hits"][0]["compaction_id"] == "c1"
    assert out["truncated"] is False
    # hit cap is honored
    capped = tool_grep(store, obj, "acme", "seq", max_hits=1)
    assert len(capped["hits"]) == 1 and capped["truncated"] is True


def test_grep_bad_pattern_returns_error_not_crash():
    store = _store()
    out = tool_grep(store, InMemoryObjectStore(), "acme", "([unclosed")
    assert "error" in out and out["hits"] == []


def test_thread_stitches_a_sessions_slices():
    store = _store()
    arc = tool_thread(store, "acme", "c1")
    assert {r["id"] for r in arc} == {"c1", "c1b"}


def test_list_projects_and_engineers_scoped():
    store = _store()
    assert set(tool_list_projects(store, "acme")) == {"checkout", "pipeline"}
    engineers = {e["id"] for e in tool_list_engineers(store, "acme")}
    assert engineers == {"a@acme.dev", "b@acme.dev"}
    assert "z@other.dev" not in engineers


# ── transport: auth boundary + mount gating (needs the mcp extra) ────────────
_INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "t", "version": "1"}},
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _app(enable: bool):
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=enable)
    store = _store()
    return create_app(cfg, store, InMemoryObjectStore(), ScriptedProvider([]))


@pytest.mark.skipif(not available(), reason="mcp extra not installed")
def test_mcp_endpoint_requires_founder_token():
    with TestClient(_app(True)) as c:
        assert c.post("/mcp/", json=_INIT, headers=_MCP_HEADERS).status_code == 401
        bad = issue_founder_token("WRONG" * 8, org_id="acme")
        assert c.post(
            "/mcp/", json=_INIT, headers={**_MCP_HEADERS, "Authorization": f"Bearer {bad}"}
        ).status_code == 401
        good = issue_founder_token("x" * 40, org_id="acme")
        for separator in (" ", "  "):
            headers = {**_MCP_HEADERS, "Authorization": f"Bearer{separator}{good}"}
            assert c.post("/mcp/", json=_INIT, headers=headers).status_code == 200


@pytest.mark.skipif(not available(), reason="mcp extra not installed")
def test_mcp_endpoint_absent_when_flag_off():
    with TestClient(_app(False)) as c:
        assert c.post("/mcp/", json=_INIT, headers=_MCP_HEADERS).status_code == 404


# ── the diagnosis, which is what actually cost a production deploy ────────
def test_unavailable_reason_tells_absent_apart_from_incompatible(monkeypatch) -> None:
    """mcp 2.0.0 dropped mcp.server.fastmcp. The old guard caught every exception
    around that import and reported "the extra is missing", so a container refused
    to start telling the operator to install a package that WAS installed. These
    two failures must never collapse into one message again."""
    import builtins

    real_import = builtins.__import__

    def fake(name, *args, **kw):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kw)

    monkeypatch.setattr(builtins, "__import__", fake)
    absent = founder_mcp.unavailable_reason()
    assert "not installed" in absent and "uv sync --extra mcp" in absent

    def fake_v2(name, *args, **kw):
        if name == "mcp.server.fastmcp":
            raise ModuleNotFoundError("No module named 'mcp.server.fastmcp'")
        if name == "mcp":
            return real_import("sys")  # stands in for an installed mcp package
        return real_import(name, *args, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_v2)
    incompatible = founder_mcp.unavailable_reason()
    assert "not installed" not in incompatible
    assert "mcp.server.fastmcp" in incompatible and "2.0" in incompatible
    assert founder_mcp.available() is False


def _call_tool(client, token, name, **arguments):
    rpc = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
           "params": {"name": name, "arguments": arguments}}
    return client.post("/mcp/", json=rpc, headers={
        **_MCP_HEADERS, "Authorization": f"Bearer {token}", "Mcp-Session-Id": "reused",
    })


def _tool_result(response):
    assert response.status_code == 200
    event = next(s[6:] for s in response.text.splitlines() if s.startswith("data: "))
    return json.loads(event)["result"]


def test_stateless_mcp_tool_rechecks_each_grant_on_reused_transport(monkeypatch):
    store = _store()
    secret = "x" * 40
    cfg = ServerConfig(jwt_secret=secret, admin_token="adm", enable_founder_mcp=True)
    first = named_founder_token(store, secret, "acme")
    other = named_founder_token(store, secret, "other")
    legacy = issue_founder_token(secret, org_id="acme")
    expired = issue_founder_token(secret, org_id="acme", expires_days=-1)
    app = create_app(cfg, store, InMemoryObjectStore(), ScriptedProvider([]))
    with TestClient(app) as client:
        for token, expected in ((first, {"checkout", "pipeline"}), (other, {"secret"}),
                                (legacy, {"checkout", "pipeline"})):
            result = _tool_result(_call_tool(client, token, "list_projects"))
            assert not result["isError"]
            assert {x["text"] for x in result["content"]} == expected

        def forbidden(*args):
            pytest.fail("denied credential reached the tool")

        monkeypatch.setattr(founder_mcp, "tool_list_projects", forbidden)
        store.revoke_token(other)
        with store.transaction() as db:
            db.delete(db.get_one(ProjectMembershipRow, ("acme", "owner-acme")))
        for token, status in ((other, 401), (expired, 401), (first, 403)):
            assert _call_tool(client, token, "list_projects").status_code == status
    assert len(store.list_founder_audit("acme")) == 2
    assert len(store.list_founder_audit("other")) == 1
    with store.transaction() as db:
        rows = db.exec(select(ProjectAuditRow).where(ProjectAuditRow.ingress == "mcp")).all()
        assert {(r.org_id, r.grant_ref, r.outcome) for r in rows} == {
            (org, store.token_fingerprint(token), outcome) for org, token, outcome in (
                ("acme", first, "allow"), ("other", other, "allow"), ("acme", legacy, "allow"),
                ("acme", first, "deny"), ("other", other, "deny"), ("acme", expired, "deny"),
            )
        }


def test_mcp_failed_raw_read_keeps_both_admission_records(head_store, monkeypatch):
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    head_store.create_org("acme", "Acme")
    token = named_founder_token(head_store, cfg.jwt_secret, "acme")
    head_store.record_raw("c1", "acme", "acme/c1.jsonl")
    objects = InMemoryObjectStore()

    def fail_storage(key):
        assert key == "acme/c1.jsonl"
        assert [r.query for r in head_store.list_founder_audit("acme")] == ["[mcp] read_raw c1"]
        with head_store.transaction() as db:
            row = db.exec(select(ProjectAuditRow)).one()
            assert (row.org_id, row.user_id, row.grant_ref) == (
                "acme", "owner-acme", head_store.token_fingerprint(token),
            )
            assert (row.ingress, row.action, row.outcome) == ("mcp", "oversight.read", "allow")
        raise OSError("storage unavailable")

    monkeypatch.setattr(objects, "get", fail_storage)
    with TestClient(create_app(cfg, head_store, objects, ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, "read_raw", compaction_id="c1"))
    assert result["isError"]
    assert "storage unavailable" in result["content"][0]["text"]


def test_mcp_rechecks_membership_between_http_and_tool_admission(monkeypatch):
    store = _store()
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    token = named_founder_token(store, cfg.jwt_secret, "acme")
    check = founder_mcp.FounderAccess.check

    def remove_after_http_admission(access, org, **kwargs):
        admitted = check(access, org, **kwargs)
        if org is None:  # The transport derives the project from the bearer.
            with store.transaction() as db:
                db.delete(db.get_one(ProjectMembershipRow, (admitted, "owner-acme")))
        return admitted

    monkeypatch.setattr(founder_mcp.FounderAccess, "check", remove_after_http_admission)
    lookup = Mock(wraps=founder_mcp.tool_list_projects)
    monkeypatch.setattr(founder_mcp, "tool_list_projects", lookup)
    with TestClient(create_app(cfg, store, InMemoryObjectStore(), ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, "list_projects"))
    assert result["isError"]
    lookup.assert_not_called()
    assert not store.list_founder_audit("acme")
    with store.transaction() as db:
        row = db.exec(select(ProjectAuditRow)).one()
        assert (row.user_id, row.grant_ref, row.outcome) == (
            "owner-acme", store.token_fingerprint(token), "deny",
        )


def test_mcp_revocation_during_retrieval_blocks_publication(monkeypatch):
    store = _store()
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    token = named_founder_token(store, cfg.jwt_secret, "acme")

    def revoke_during_lookup(store, org):
        projects = store.list_projects(org)
        store.revoke_token(token)
        return projects

    monkeypatch.setattr(founder_mcp, "tool_list_projects", revoke_during_lookup)
    with TestClient(create_app(cfg, store, InMemoryObjectStore(), ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, "list_projects"))
    assert result["isError"]
    assert "checkout" not in str(result) and "pipeline" not in str(result)
    assert len(store.list_founder_audit("acme")) == 1
    with store.transaction() as db:
        rows = db.exec(select(ProjectAuditRow)).all()
        assert sorted(r.outcome for r in rows) == ["allow", "deny"]


def test_mcp_grep_revocation_during_first_fetch_stops_scan(monkeypatch):
    store = _store()
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    token = named_founder_token(store, cfg.jwt_secret, "acme")
    objects = InMemoryObjectStore()
    for cid in ("c1", "c2"):
        store.record_raw(cid, "acme", f"acme/{cid}.jsonl")

    def revoke_during_fetch(key):
        store.revoke_token(token)
        return b'{"text":"private transcript"}'

    fetch = Mock(side_effect=revoke_during_fetch)
    monkeypatch.setattr(objects, "get", fetch)
    with TestClient(create_app(cfg, store, objects, ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, "grep", pattern="private"))
    fetch.assert_called_once()
    assert result["isError"]
    assert "private transcript" not in str(result)
    with store.transaction() as db:
        rows = db.exec(select(ProjectAuditRow)).all()
        assert sorted(r.outcome for r in rows) == ["allow", "deny"]
        assert {r.resource for r in rows} == {hashlib.sha256(b"grep").hexdigest()}


@pytest.mark.parametrize(("name", "arguments"), [
    ("grep", {"pattern": "private"}), ("read_raw", {"compaction_id": "c1"}),
])
def test_mcp_revocation_after_key_lookup_stops_object_fetch(monkeypatch, name, arguments):
    store = _store()
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    token = named_founder_token(store, cfg.jwt_secret, "acme")
    store.record_raw("c1", "acme", "acme/c1.jsonl")
    get_raw_key = ServerStore.get_raw_key

    def revoke_after_key_lookup(scoped_store, compaction_id, org):
        key = get_raw_key(scoped_store, compaction_id, org)
        if key:
            store.revoke_token(token)
        return key

    monkeypatch.setattr(ServerStore, "get_raw_key", revoke_after_key_lookup)
    objects = InMemoryObjectStore()
    fetch = Mock(wraps=objects.get)
    monkeypatch.setattr(objects, "get", fetch)
    with TestClient(create_app(cfg, store, objects, ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, name, **arguments))
    assert result["isError"]
    fetch.assert_not_called()


def test_mcp_database_transactions_run_off_event_loop(monkeypatch):
    store = _store()
    cfg = ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_founder_mcp=True)
    token = named_founder_token(store, cfg.jwt_secret, "acme")
    transaction = founder_mcp.FounderAccess.transaction
    checked = []

    def worker_transaction(access, org, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        checked.append(org)
        return transaction(access, org, **kwargs)

    monkeypatch.setattr(founder_mcp.FounderAccess, "transaction", worker_transaction)
    with TestClient(create_app(cfg, store, InMemoryObjectStore(), ScriptedProvider([]))) as client:
        result = _tool_result(_call_tool(client, token, "list_projects"))
    assert not result["isError"]
    # HTTP admission, tool admission, project lookup, then result publication.
    assert checked == [None, "acme", "acme", "acme"]
