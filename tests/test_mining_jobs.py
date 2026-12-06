"""Mining runs are durable tenant jobs: one active run per project, shared by both
consoles and every replica, with proposals published exactly once.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from conftest import run_pending_jobs
from manthana.schemas import EngineeringCompaction, Outcome, Surface
from manthana.server import ServerConfig, ServerStore, pass_jobs
from manthana.server.jobs import FoundationInactive, LeaseLost, open_queue
from manthana.server.metering import QuotaExceededError
from manthana.server.mining import DONE, latest_mining, run_mine_job, start_mining
from manthana.server.storage import make_object_store
from sqlalchemy import text

_NOW = datetime.now(UTC)


def _config() -> ServerConfig:
    return ServerConfig(jwt_secret="x" * 40, admin_token="adm", mine_window_days=90)


def _seed(store: ServerStore, org: str = "o1", n: int = 4) -> None:
    store.create_org(org, org.upper())
    for i in range(n):
        at = _NOW - timedelta(days=1)
        store.ingest_compaction(
            EngineeringCompaction(
                id=f"{org}-c{i}", session_id=f"s{i}", actor=f"e{i}@x.com",
                surface=Surface.claude_code, project="ci", started_at=at, ended_at=at,
                duration_seconds=60.0, task_intent="fix flaky pytest timeout in CI",
                approach="raised the timeout and pinned the fixture", outcome=Outcome.success,
                released=True, source="full",
            ),
            org_id=org, team_id="t1",
        )


def test_handler_is_registered() -> None:
    assert pass_jobs.HANDLERS["mine"] is run_mine_job


def test_one_active_run_per_project_across_starts(head_store) -> None:
    _seed(head_store)
    config = _config()
    first, started = start_mining(head_store, config, "o1", requester="founder-a")
    again, started_again = start_mining(head_store, config, "o1", requester="founder-b")
    assert started is True and started_again is False and again == first
    _seed(head_store, "o2")
    _other, other_started = start_mining(head_store, config, "o2")
    assert other_started is True  # per project, not global


def test_finished_run_survives_a_restart_and_stays_in_its_project(head_store) -> None:
    _seed(head_store)
    _seed(head_store, "o2", n=0)
    config = _config()
    start_mining(head_store, config, "o1")
    assert run_pending_jobs(head_store, config) == 1

    reopened = ServerStore(head_store.engine)  # a fresh process on the same database
    run = latest_mining(reopened, config, "o1")
    assert run is not None and run.state == DONE and run.queued >= 1
    assert latest_mining(reopened, config, "o2") is None
    assert head_store.list_queue("o2") == []


def test_redelivered_job_publishes_proposals_once(head_store) -> None:
    _seed(head_store)
    config = _config()
    job_id, _ = start_mining(head_store, config, "o1")
    queue = open_queue(head_store.engine)
    lease = queue.claim("w1")
    assert lease is not None and lease.id == job_id
    blobs = make_object_store(config)
    run_mine_job(lease, head_store, config, blobs)
    queued = len(head_store.list_queue("o1"))
    assert queued >= 1
    # A stale copy of the same delivery runs again after the job already finished:
    # its lease no longer owns the job, so it stops before publishing anything.
    with pytest.raises(LeaseLost):
        run_mine_job(lease, head_store, config, blobs)
    assert len(head_store.list_queue("o1")) == queued
    row = queue.get(job_id)
    assert row is not None and row.state == "done"


def test_spent_budget_refuses_to_start(head_store) -> None:
    _seed(head_store)
    head_store.set_org_quota("o1", 1.0)
    head_store.add_llm_usage("o1", _NOW.strftime("%Y-%m"), input_tokens=0, output_tokens=0,
                             est_cost_usd=5.0)
    with pytest.raises(QuotaExceededError):
        start_mining(head_store, _config(), "o1")


def test_no_new_runs_before_activation(head_store) -> None:
    _seed(head_store)
    with head_store.transaction() as db:
        db.execute(text("UPDATE foundation_state SET phase='legacy'"))
    with pytest.raises(FoundationInactive):
        start_mining(head_store, _config(), "o1")
