"""Consolidation publishes under the job lease: per-digest atomic effects, at most once,
and never over a human edit, purge or another job's result.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from manthana.schemas import (
    EngineeringCompaction,
    KnowledgeNote,
    NoteEntities,
    NoteKind,
    NoteSource,
    NoteStatus,
    Outcome,
    Surface,
)
from manthana.server import ServerConfig, ServerStore, pass_jobs
from manthana.server.consolidate import ConsolidateStats, consolidate_org, run_consolidate_job
from manthana.server.fencing import ALREADY_PUBLISHED, lease_fence
from manthana.server.jobs import LeaseLost, open_queue
from manthana.skills.embed import HashingEmbedder
from sqlalchemy import text

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_NOW = datetime(2026, 1, 2, tzinfo=UTC)


def _config() -> ServerConfig:
    return ServerConfig(jwt_secret="x" * 40, admin_token="adm")


def _comp(cid: str = "c1") -> EngineeringCompaction:
    return EngineeringCompaction(
        id=cid, session_id=f"s-{cid}", actor="suraj@x.com", surface=Surface.claude_code,
        project="bench", started_at=_T0, ended_at=_T0, duration_seconds=60.0,
        task_intent="run the BIRD benchmark", approach="fixed the eval harness",
        outcome=Outcome.success, released=True, source="full",
        files_touched=["eval/harness.py"],
    )


def _note() -> KnowledgeNote:
    return KnowledgeNote(
        id="kn-1", org_id="o1", kind=NoteKind.benchmark, title="BIRD accuracy is 61%",
        body="Latest BIRD run hit 61% exec accuracy.", scope="project:bench",
        entities=NoteEntities(projects=["bench"], files=["eval/harness.py"]),
        evidence=["c0"], actors=["mira@x.com"], source=NoteSource.ai,
        status=NoteStatus.established, created_at=_T0, updated_at=_T0,
    )


_REFINE = json.dumps({
    "verdicts": [{"note_id": "kn-1", "relation": "refines",
                  "updated_body": "BIRD is now 64% after the harness fix."}],
    "new_notes": [{"kind": "decision", "title": "Pin torch 2.4", "body": "2.5 breaks the eval."}],
})


@pytest.fixture
def seeded(head_store: ServerStore):
    head_store.create_org("o1", "Org")
    head_store.ingest_compaction(_comp(), org_id="o1", team_id="t1")
    head_store.upsert_note(_note())
    queue = open_queue(head_store.engine)
    queue.enqueue("o1", "consolidate", "admin", {"org_id": "o1"})
    lease = queue.claim("w1")
    assert lease is not None
    return head_store, queue, lease


def _run(store: ServerStore, provider, fence) -> ConsolidateStats:
    return consolidate_org(store, provider, _config(), org_id="o1", limit=10,
                           embedder=HashingEmbedder(), now=_NOW, fence=fence)


class _Fixed:
    name = "test"

    def __init__(self, reply: str, before=None) -> None:
        self.reply, self.before = reply, before

    def complete(self, prompt: str) -> str:
        if self.before:
            self.before()
        return self.reply


def test_handler_is_registered() -> None:
    assert pass_jobs.HANDLERS["consolidate"] is run_consolidate_job


def test_plan_lands_atomically_and_only_once(seeded) -> None:
    store, queue, lease = seeded
    fence = lease_fence(store, queue, lease)
    stats = _run(store, _Fixed(_REFINE), fence)
    assert stats.consolidated == 1 and stats.refined == 1 and stats.new_notes == 1
    old = store.get_note("kn-1", "o1")
    assert old is not None and old.status == NoteStatus.superseded
    live = store.query_notes("o1", exclude_superseded=True)
    assert sorted(n.title for n in live) == ["BIRD accuracy is 61%", "Pin torch 2.4"]
    assert store.list_unconsolidated("o1") == []
    assert fence("o1", "consolidate:c1:done", lambda db: pytest.fail("twice")) is ALREADY_PUBLISHED


def test_human_edit_during_inference_wins(seeded) -> None:
    store, queue, lease = seeded

    def human_edit() -> None:
        edited = _note().model_copy(update={"body": "Mira: it's 62%, not 61%.",
                                            "source": NoteSource.human})
        store.upsert_note(edited)

    stats = _run(store, _Fixed(_REFINE, before=human_edit), lease_fence(store, queue, lease))
    assert stats.consolidated == 0
    note = store.get_note("kn-1", "o1")
    assert note is not None and note.body == "Mira: it's 62%, not 61%."
    assert note.status != NoteStatus.superseded
    assert [n.title for n in store.query_notes("o1")] == ["BIRD accuracy is 61%"]
    # No attempt spent: the digest is picked up again with fresh reads.
    assert [c.id for c in store.list_unconsolidated("o1")] == ["c1"]


def test_purge_during_inference_writes_nothing(seeded) -> None:
    store, queue, lease = seeded
    purge = lambda: store.delete_compactions("o1", ["c1"])  # noqa: E731
    stats = _run(store, _Fixed(_REFINE, before=purge), lease_fence(store, queue, lease))
    assert stats.consolidated == 0
    assert [n.title for n in store.query_notes("o1")] == ["BIRD accuracy is 61%"]


def test_another_job_finishing_first_is_not_applied_twice(seeded) -> None:
    store, queue, lease = seeded

    def other_job() -> None:
        store.mark_consolidated("o1", "c1")

    stats = _run(store, _Fixed(_REFINE, before=other_job), lease_fence(store, queue, lease))
    assert stats.consolidated == 0
    assert store.get_note("kn-1", "o1").status != NoteStatus.superseded  # type: ignore[union-attr]


def test_lost_lease_publishes_nothing(seeded) -> None:
    store, queue, lease = seeded

    def expire() -> None:
        with store.transaction() as db:
            db.execute(text("UPDATE jobs SET available_at=0"))

    with pytest.raises(LeaseLost):
        _run(store, _Fixed(_REFINE, before=expire), lease_fence(store, queue, lease))
    assert [c.id for c in store.list_unconsolidated("o1")] == ["c1"]
    assert store.get_note("kn-1", "o1").status != NoteStatus.superseded  # type: ignore[union-attr]


def test_redelivered_failure_counts_one_attempt(seeded) -> None:
    store, queue, lease = seeded
    fence = lease_fence(store, queue, lease)
    for _ in range(2):
        _run(store, _Fixed("not json"), fence)
    meta = store.consolidation_meta("o1")
    assert meta["c1"].attempts == 1


def test_standalone_caller_keeps_stats(head_store: ServerStore) -> None:
    head_store.create_org("o1", "Org")
    head_store.ingest_compaction(_comp(), org_id="o1", team_id="t1")
    head_store.upsert_note(_note())
    stats = _run(head_store, _Fixed(_REFINE), None)
    assert stats.consolidated == 1 and stats.refined == 1 and stats.new_notes == 1
