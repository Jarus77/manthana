"""Enrichment publishes through the job lease: one transaction per item, at most once.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from manthana.schemas import EngineeringCompaction, Outcome, Role, Surface, Turn
from manthana.server import ServerConfig, ServerStore, pass_jobs
from manthana.server.enrich.enricher import (
    ALREADY_PUBLISHED,
    enrich_org,
    lease_fence,
    run_enrich_job,
)
from manthana.server.jobs import LeaseLost, open_queue
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore
from sqlalchemy import text

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_GOOD = {
    "task_intent": "wire up the webhook retry path",
    "approach": "traced api/webhook.py, added backoff",
    "outcome": "success",
    "human_rationale": [
        {
            "claim": "Linear backoff because the processor charges per attempt.",
            "quote": "no, back off linearly, the processor bills every retry",
            "concepts": ["retries"],
        }
    ],
}


def _config() -> ServerConfig:
    return ServerConfig(jwt_secret="x" * 40, admin_token="adm", enable_rationale_notes=True)


def _digest(cid: str = "c1", task: str = "fix the webhook") -> EngineeringCompaction:
    return EngineeringCompaction(
        id=cid, session_id=f"s-{cid}", actor="e@x.com", surface=Surface.claude_code,
        project="demo", started_at=_T0, ended_at=_T0, duration_seconds=42.0,
        task_intent=task, approach="", outcome=Outcome.partial, tier_used="opus",
        est_cost_usd=0.5, total_tokens=1234, released=True, source="pending",
    )


def _raw(store: ServerStore, blobs: InMemoryObjectStore, cid: str = "c1") -> None:
    turns = [
        Turn(id=f"{cid}-{i}", session_id=f"s-{cid}", actor="e@x.com", seq=i,
             role=Role.user, content=f"turn {i}")
        for i in range(3)
    ]
    key = f"raw/o1/{cid}.jsonl"
    blobs.put(key, "\n".join(t.model_dump_json() for t in turns).encode())
    store.record_raw(cid, "o1", key)


@pytest.fixture
def seeded(head_store: ServerStore):
    head_store.create_org("o1", "Org")
    head_store.ingest_compaction(_digest(), org_id="o1", team_id="t1")
    blobs = InMemoryObjectStore()
    _raw(head_store, blobs)
    queue = open_queue(head_store.engine)
    queue.enqueue("o1", "enrich", "admin", {"org_id": "o1"})
    lease = queue.claim("w1")
    assert lease is not None
    return head_store, blobs, queue, lease


def _notes(store: ServerStore) -> list:
    return store.query_notes("o1", kind="rationale")


def test_handler_is_registered() -> None:
    assert pass_jobs.HANDLERS["enrich"] is run_enrich_job


def test_digest_and_rationale_land_together_once(seeded) -> None:
    store, blobs, queue, lease = seeded
    fence = lease_fence(store, queue, lease)
    stats = enrich_org(store, blobs, ScriptedProvider([json.dumps(_GOOD)]), _config(),
                       org_id="o1", limit=5, fence=fence)
    assert stats.enriched == 1 and stats.rationale == 1
    digest = store.get_compaction("c1", "o1")
    assert digest is not None and digest.source != "pending"
    assert len(_notes(store)) == 1
    # A redelivered job finds the receipt and publishes nothing new.
    again = fence("o1", "enrich:c1:done", lambda db: pytest.fail("published twice"))
    assert again is ALREADY_PUBLISHED
    assert len(_notes(store)) == 1


class _Reingest:
    """Changes the stored digest while the model is thinking."""
    name = "test"


    def __init__(self, store: ServerStore) -> None:
        self.store = store

    def complete(self, prompt: str) -> str:
        self.store.ingest_compaction(_digest(task="a newer upload"), org_id="o1", team_id="t1")
        return json.dumps(_GOOD)


def test_reingest_during_inference_wins(seeded) -> None:
    store, blobs, queue, lease = seeded
    stats = enrich_org(store, blobs, _Reingest(store), _config(), org_id="o1", limit=5,
                       fence=lease_fence(store, queue, lease))
    assert stats.enriched == 0 and stats.failed == 1
    digest = store.get_compaction("c1", "o1")
    assert digest is not None and digest.task_intent == "a newer upload"
    assert digest.source == "pending"
    assert _notes(store) == []


class _Purge:
    name = "test"

    def __init__(self, store: ServerStore) -> None:
        self.store = store

    def complete(self, prompt: str) -> str:
        self.store.delete_compactions("o1", ["c1"])
        return json.dumps(_GOOD)


def test_purge_during_inference_leaves_no_orphan_rationale(seeded) -> None:
    store, blobs, queue, lease = seeded
    stats = enrich_org(store, blobs, _Purge(store), _config(), org_id="o1", limit=5,
                       fence=lease_fence(store, queue, lease))
    assert stats.enriched == 0
    assert store.get_compaction("c1", "o1") is None
    assert _notes(store) == []


class _Expire:
    """The lease runs out while the provider is still working."""
    name = "test"


    def __init__(self, store: ServerStore) -> None:
        self.store = store

    def complete(self, prompt: str) -> str:
        with self.store.transaction() as db:
            db.execute(text("UPDATE jobs SET available_at=0"))
        return json.dumps(_GOOD)


def test_lost_lease_publishes_nothing(seeded) -> None:
    store, blobs, queue, lease = seeded
    with pytest.raises(LeaseLost):
        enrich_org(store, blobs, _Expire(store), _config(), org_id="o1", limit=5,
                   fence=lease_fence(store, queue, lease))
    digest = store.get_compaction("c1", "o1")
    assert digest is not None and digest.source == "pending"
    assert _notes(store) == []


class _Boom:
    name = "test"

    def complete(self, prompt: str) -> str:
        raise RuntimeError("provider down")


def test_redelivered_failure_counts_one_attempt(seeded) -> None:
    store, blobs, queue, lease = seeded
    fence = lease_fence(store, queue, lease)
    for _ in range(2):  # the same job delivered twice
        enrich_org(store, blobs, _Boom(), _config(), org_id="o1", limit=5, fence=fence)
    state = store.get_enrichment_state("o1", "c1")
    assert state is not None and state.state == "failed" and state.attempts == 1


def test_direct_python_entry_point_still_works(head_store: ServerStore) -> None:
    head_store.create_org("o1", "Org")
    head_store.ingest_compaction(_digest(), org_id="o1", team_id="t1")
    blobs = InMemoryObjectStore()
    _raw(head_store, blobs)
    stats = enrich_org(head_store, blobs, ScriptedProvider([json.dumps(_GOOD)]), _config(),
                       org_id="o1", limit=5)
    assert stats.enriched == 1 and stats.rationale == 1
