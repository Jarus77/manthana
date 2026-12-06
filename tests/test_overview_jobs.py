"""Project overviews publish under the job lease: one article per change, never over a
human description, a moved contributor set or another job's first publication.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from manthana.schemas import EngineeringCompaction, NoteKind, NoteSource, Outcome, Surface
from manthana.server import ServerConfig, ServerStore, pass_jobs
from manthana.server.fencing import lease_fence, plain_fence
from manthana.server.jobs import LeaseLost, open_queue
from manthana.server.overview import OverviewStats, refresh_org_overviews, run_overview_job
from sqlalchemy import text

_NOW = datetime(2026, 3, 1, tzinfo=UTC)
_GOOD = json.dumps({
    "title": "scribe",
    "what_this_is": "scribe is a transcription service.",
    "current_state": ["Whisper wrapper wired to the API endpoint"],
    "open_questions": [],
    "change_summary": "wired the transcription endpoint",
})


def _config() -> ServerConfig:
    return ServerConfig(jwt_secret="x" * 40, admin_token="adm", overview_min_sessions=2)


def _comp(cid: str) -> EngineeringCompaction:
    at = _NOW - timedelta(days=1)
    return EngineeringCompaction(
        id=cid, session_id=f"s-{cid}", actor="a@x.com", surface=Surface.claude_code,
        project="scribe", started_at=at, ended_at=at, duration_seconds=60.0,
        task_intent="wire up the transcription endpoint", approach="added a Whisper wrapper",
        outcome=Outcome.success, released=True, source="full",
        files_touched=["src/scribe/api.py"],
    )


class _Fixed:
    name = "test"

    def __init__(self, reply: str = _GOOD, before=None) -> None:
        self.reply, self.before, self.calls = reply, before, 0

    def complete(self, prompt: str) -> str:
        self.calls += 1
        if self.before:
            self.before()
        return self.reply


@pytest.fixture
def seeded(head_store: ServerStore):
    head_store.create_org("o1", "Acme")
    head_store.create_team("t1", "o1", "Platform")
    for cid in ("c1", "c2"):
        head_store.ingest_compaction(_comp(cid), org_id="o1", team_id="t1")
    queue = open_queue(head_store.engine)
    queue.enqueue("o1", "overview", "admin", {"org_id": "o1"})
    lease = queue.claim("w1")
    assert lease is not None
    return head_store, queue, lease


def _run(store: ServerStore, provider, fence) -> OverviewStats:
    return refresh_org_overviews(store, provider, _config(), org_id="o1", limit=10,
                                 now=_NOW, fence=fence)


def _overviews(store: ServerStore) -> list:
    return store.query_notes("o1", kind=str(NoteKind.project_overview), exclude_superseded=True)


def test_handler_is_registered() -> None:
    assert pass_jobs.HANDLERS["overview"] is run_overview_job


def test_first_publication_wins_once(seeded) -> None:
    store, queue, lease = seeded

    def rival_publishes_first() -> None:
        _run(store, _Fixed(), plain_fence(store))

    stats = _run(store, _Fixed(before=rival_publishes_first), lease_fence(store, queue, lease))
    assert stats.written == 0
    assert len(_overviews(store)) == 1
    state = store.get_overview_state("o1", "scribe")
    assert state is not None and state.note_id == _overviews(store)[0].id


def test_human_edit_during_inference_is_kept(seeded) -> None:
    store, queue, lease = seeded
    _run(store, _Fixed(), plain_fence(store))
    store.ingest_compaction(_comp("c3"), org_id="o1", team_id="t1")  # new work

    def human_edit() -> None:
        from manthana.server.teach import edit

        ai = _overviews(store)[0]
        edit(store, "o1", ai.id, title="scribe", body="Humans know best.", author="me@x.com")

    stats = _run(store, _Fixed(before=human_edit), lease_fence(store, queue, lease))
    assert stats.written == 0 and stats.skipped_human == 1
    current = _overviews(store)
    assert len(current) == 1 and current[0].source == NoteSource.human
    state = store.get_overview_state("o1", "scribe")
    assert state is not None and state.state == "human_held"


def test_contributor_set_change_during_inference_retries_later(seeded) -> None:
    store, queue, lease = seeded
    late = lambda: store.ingest_compaction(_comp("c9"), org_id="o1", team_id="t1")  # noqa: E731
    stats = _run(store, _Fixed(before=late), lease_fence(store, queue, lease))
    assert stats.written == 0
    assert _overviews(store) == []
    assert store.get_overview_state("o1", "scribe") is None


def test_lost_lease_publishes_nothing(seeded) -> None:
    store, queue, lease = seeded

    def expire() -> None:
        with store.transaction() as db:
            db.execute(text("UPDATE jobs SET available_at=0"))

    with pytest.raises(LeaseLost):
        _run(store, _Fixed(before=expire), lease_fence(store, queue, lease))
    assert _overviews(store) == []
    assert store.get_overview_state("o1", "scribe") is None


def test_redelivered_failure_counts_one_attempt(seeded) -> None:
    store, queue, lease = seeded
    fence = lease_fence(store, queue, lease)
    for _ in range(2):
        _run(store, _Fixed(reply="not json"), fence)
    state = store.get_overview_state("o1", "scribe")
    assert state is not None and state.state == "failed" and state.attempts == 1


def test_standalone_caller_keeps_stats(head_store: ServerStore) -> None:
    head_store.create_org("o1", "Acme")
    head_store.create_team("t1", "o1", "Platform")
    for cid in ("c1", "c2"):
        head_store.ingest_compaction(_comp(cid), org_id="o1", team_id="t1")
    stats = _run(head_store, _Fixed(), None)
    assert stats.written == 1 and len(_overviews(head_store)) == 1
