"""Thread events: ordered, replayable, authorized at every read and append, and
tombstoned in place when the evidence behind a derived copy is purged.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import run_pending_jobs
from fastapi import HTTPException
from manthana.schemas import EngineeringCompaction, Outcome, Surface
from manthana.server import ServerConfig, ServerStore, mining
from manthana.server.collaboration import create_thread
from manthana.server.events import (
    MAX_PAGE,
    PURGED_NOTICE,
    EventConflict,
    append_derived_event,
    append_event,
    read_events,
)
from manthana.server.jobs import open_queue
from manthana.server.mining import latest_mining, start_mining
from sqlalchemy import text
from test_collaboration_access import CONFIG, denied, grant, project, seat

_NOW = datetime.now(UTC)


@pytest.fixture
def room(head_store: ServerStore):
    project(head_store)
    founder = seat(head_store, "one", "founder", "founder")
    a, b = seat(head_store, "one", "a"), seat(head_store, "one", "b")
    grant(head_store, founder, "core", "a", "b")
    with head_store.transaction() as db:
        shared = create_thread(db, a, "one", "core", title="Shared", visibility="shared")
    return head_store, founder, a, b, shared


def _post(store, p, thread, request_id, body="hello", room="core"):
    with store.transaction() as db:
        return append_event(db, p, "one", room, thread, request_id=request_id, text=body)


def _read(store, p, thread, after=0, limit=50, org="one", room="core"):
    with store.transaction() as db:
        return read_events(db, p, org, room, thread, after=after, limit=limit)


def test_parallel_appends_are_gapless_and_replay_in_order(room) -> None:
    store, _, a, b, thread = room
    with ThreadPoolExecutor(8) as pool:
        posted = list(pool.map(lambda i: _post(store, (a, b)[i % 2], thread, f"r{i}", f"m{i}"),
                               range(20)))
    assert sorted(e.seq for e in posted) == list(range(1, 21))
    pages, after = [], 0
    while page := _read(store, b, thread, after=after, limit=7):
        pages.append(page)
        after = page[-1].seq
    assert [len(p) for p in pages] == [7, 7, 6]
    replay = [e for p in pages for e in p]
    assert [e.seq for e in replay] == list(range(1, 21))
    assert {e.id: e.seq for e in replay} == {e.id: e.seq for e in posted}


def test_same_request_returns_same_event_and_changed_text_conflicts(room) -> None:
    store, _, a, b, thread = room
    first = _post(store, a, thread, "req-1", "deploy at noon")
    assert _post(store, a, thread, "req-1", "deploy at noon") == first
    with pytest.raises(EventConflict):
        _post(store, a, thread, "req-1", "deploy at one")
    other = _post(store, b, thread, "req-1", "a different person, same key")
    assert other.id != first.id and other.seq == 2
    assert [e.seq for e in _read(store, a, thread)] == [1, 2]


def test_cursor_is_exclusive_and_page_size_is_bounded(room) -> None:
    store, _, a, b, thread = room
    for i in range(2):
        _post(store, a, thread, f"r{i}")
    seen = _read(store, b, thread)
    _post(store, a, thread, "r2", "late")
    assert [e.text for e in _read(store, b, thread, after=seen[-1].seq)] == ["late"]
    assert _read(store, b, thread, after=3) == []
    for after, limit in ((0, 0), (0, MAX_PAGE + 1), (-1, 10)):
        with pytest.raises(ValueError):
            _read(store, b, thread, after=after, limit=limit)
    assert len(_read(store, b, thread, limit=1)) == 1


def test_losing_the_room_denies_the_next_read_and_append(room) -> None:
    store, founder, a, b, thread = room
    _post(store, a, thread, "r0")
    grant(store, founder, "core", "b", present=False)
    denied(_read, store, b, thread)
    denied(_post, store, b, thread, "r1")
    with store.transaction() as db:
        db.execute(text("DELETE FROM project_memberships WHERE user_id='a'"))
    denied(_read, store, a, thread)


def test_private_and_foreign_events_are_invisible(room) -> None:
    store, founder, a, b, _ = room
    with store.transaction() as db:
        private = create_thread(db, a, "one", "core", title="Mine")
    _post(store, a, private, "r0", "draft")
    denied(_read, store, b, private)
    denied(_post, store, b, private, "r1")
    project(store, "two")
    founder_two = seat(store, "two", "founder", "founder")
    a_two = seat(store, "two", "a")
    grant(store, founder_two, "core", "a")
    denied(_read, store, a_two, private, org="two")
    denied(_read, store, a, private, room="ops")


def test_provenance_comes_from_the_verified_grant(room) -> None:
    store, _, a, _, thread = room
    event = _post(store, a, thread, "r0")
    assert event.actor == "a"
    assert event.source.startswith("console:") and a.grant_ref not in event.source
    assert event.grant_used.startswith("membership:")
    with store.transaction() as db:
        audit = db.execute(text("SELECT count(*) FROM project_audit WHERE action='thread.write' "
                                "AND user_id='a'")).scalar_one()
    assert audit == 1
    forged = {"request_id": "r", "text": "x", "actor": "someone-else"}
    with store.transaction() as db, pytest.raises(TypeError):
        append_event(db, a, "one", "core", thread, **forged)  # type: ignore[arg-type]


@pytest.mark.parametrize(("request_id", "body"), [("", "x"), ("r" * 129, "x"), ("r", " "),
                                                   ("r", "x" * 20_001)])
def test_event_input_is_validated(room, request_id: str, body: str) -> None:
    store, _, a, _, thread = room
    with pytest.raises(ValueError):
        _post(store, a, thread, request_id, body)


def _comp(org: str, cid: str) -> EngineeringCompaction:
    at = _NOW - timedelta(days=1)
    return EngineeringCompaction(
        id=cid, session_id=f"s-{cid}", actor="e@x.com", surface=Surface.claude_code,
        project="ci", started_at=at, ended_at=at, duration_seconds=60.0,
        task_intent="fix flaky pytest timeout in CI", approach="raised the timeout",
        outcome=Outcome.success, released=True, source="full",
    )


def test_purge_tombstones_derived_copies_in_place(room) -> None:
    store, _, a, b, thread = room
    store.ingest_compaction(_comp("one", "c1"), org_id="one", team_id="core")
    native = _post(store, a, thread, "r0", "what broke CI?")
    with store.transaction() as db:
        derived = append_derived_event(db, a, "one", "core", thread, request_id="answer-1",
                                       text="The timeout fix in c1.", evidence=["c1"])
    project(store, "two")
    founder_two = seat(store, "two", "founder", "founder")
    grant(store, founder_two, "core", "founder")
    with store.transaction() as db:
        other = create_thread(db, founder_two, "two", "core", title="T", visibility="shared")
    store.ingest_compaction(_comp("two", "c1"), org_id="two", team_id="core")
    with store.transaction() as db:
        append_derived_event(db, founder_two, "two", "core", other, request_id="x",
                             text="Same ID, other project.", evidence=["c1"])

    store.delete_compactions("one", ["c1"])

    events = _read(store, b, thread)
    assert [(e.seq, e.text) for e in events] == [(1, native.text), (2, PURGED_NOTICE)]
    assert events[1].id == derived.id
    with store.transaction() as db:
        kept = read_events(db, founder_two, "two", "core", other)
        sources = db.execute(text("SELECT org_id FROM event_sources")).scalars().all()
    assert kept[0].text == "Same ID, other project." and sources == ["two"]


def test_derived_copy_needs_live_evidence_and_publisher(room) -> None:
    store, founder, a, _, thread = room
    with store.transaction() as db, pytest.raises(ValueError):
        append_derived_event(db, a, "one", "core", thread, request_id="r", text="x",
                             evidence=["never-ingested"])
    store.ingest_compaction(_comp("one", "c1"), org_id="one", team_id="core")
    grant(store, founder, "core", "a", present=False)
    with store.transaction() as db:
        denied(append_derived_event, db, a, "one", "core", thread, request_id="r", text="x",
               evidence=["c1"])


def _seed_mining(store: ServerStore) -> None:
    for i in range(4):
        store.ingest_compaction(_comp("one", f"one-c{i}"), org_id="one", team_id="core")


def test_purge_sweeps_pending_proposals_and_mine_results(head_store) -> None:
    project(head_store)
    _seed_mining(head_store)
    head_store.enqueue_action(action_id="auto_draft_org_skill", org_id="one", payload={
        "name": "flaky", "evidence": ["one-c0", "one-c1"], "skill_md": "quotes c0"})
    head_store.enqueue_action(action_id="auto_draft_org_skill", org_id="one", payload={
        "name": "other", "evidence": ["one-c2"], "skill_md": "unrelated"})
    queue = open_queue(head_store.engine)
    job = queue.enqueue("one", "mine", "manual", {})
    lease = queue.claim("w")
    assert lease is not None and lease.id == job
    queue.finish(lease, {"state": "done", "queued": 2, "proposals": [
        {"name": "flaky", "evidence": ["one-c0", "one-c1"]},
        {"name": "other", "evidence": ["one-c2"]}]})

    head_store.delete_compactions("one", ["one-c0"])

    assert [r.data["name"] for r in head_store.list_queue("one")] == ["other"]
    result = queue.get(job)
    assert result is not None and result.result is not None
    assert [p["name"] for p in result.result["proposals"]] == ["other"]
    assert result.result["queued"] == 1


def test_mine_publisher_drops_drafts_whose_evidence_was_purged(head_store, monkeypatch) -> None:
    project(head_store)
    _seed_mining(head_store)

    def mine_then_purge(compactions, **_kw):
        head_store.delete_compactions("one", ["one-c0"])  # lands while the model works
        draft = SimpleNamespace(name="flaky", description="d")
        return [SimpleNamespace(draft=draft, skill_md="quotes c0",
                                provenance=SimpleNamespace(contributor_count=2,
                                                           evidence=["one-c0", "one-c1"])),
                SimpleNamespace(draft=SimpleNamespace(name="ok", description="d"), skill_md="s",
                                provenance=SimpleNamespace(contributor_count=2,
                                                           evidence=["one-c2", "one-c3"]))]

    monkeypatch.setattr(mining, "mine_org", mine_then_purge)
    config = ServerConfig(jwt_secret=CONFIG.jwt_secret, admin_token="adm", mine_window_days=90)
    start_mining(head_store, config, "one")
    assert run_pending_jobs(head_store, config) == 1
    assert [r.data["name"] for r in head_store.list_queue("one")] == ["ok"]
    run = latest_mining(head_store, config, "one")
    assert run is not None and run.queued == 1
    assert [p["name"] for p in run.proposals] == ["ok"]


def test_appending_requires_an_existing_thread(room) -> None:
    store, _, a, _, _ = room
    denied(_post, store, a, "missing-thread", "r0")
    with pytest.raises(HTTPException):
        _read(store, a, "missing-thread")
