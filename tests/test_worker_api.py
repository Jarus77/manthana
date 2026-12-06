"""The API runs no pass timers; admin "run now" goes through the worker.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from threading import Thread
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app, worker
from manthana.server import app as app_module
from manthana.server.jobs import open_queue
from manthana.server.llm import MockProvider
from manthana.server.storage import InMemoryObjectStore, make_object_store
from manthana.server.tables import JobRow
from sqlalchemy import text
from sqlmodel import select

ADMIN = {"x-admin-token": "adm"}


def _config(*, consolidation: bool = False, overview: bool = False) -> ServerConfig:
    return ServerConfig(
        jwt_secret="x" * 40, admin_token="adm",
        enable_consolidation=consolidation, enable_project_overview=overview,
    )


def _client(store: ServerStore, config: ServerConfig) -> TestClient:
    return TestClient(create_app(config, store, InMemoryObjectStore(), MockProvider("{}")))


def _jobs(store: ServerStore) -> list[tuple[str | None, str, str]]:
    with store.transaction() as db:
        return [(j.org_id, j.kind, j.state) for j in db.exec(select(JobRow))]


def test_lifespan_starts_no_pass_timers_or_providers(head_store, monkeypatch) -> None:
    built: list[str] = []
    for name in ("make_enrich_provider", "make_consolidate_provider"):
        monkeypatch.setattr(app_module, name, lambda *_a, _n=name: built.append(_n))
    config = _config(consolidation=True, overview=True)
    for _ in range(2):  # two API processes
        with _client(head_store, config):
            sleep(0.05)
    assert built == []
    assert _jobs(head_store) == []


def _pump_one(store: ServerStore, config: ServerConfig) -> Thread:
    """Stand-in for the worker process: claim and run the first job that appears."""

    def run() -> None:
        queue = open_queue(store.engine)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            lease = queue.claim("test-worker")
            if lease is not None:
                worker._handle(queue, lease, store, config, make_object_store(config),
                               lambda: False)
                return
            sleep(0.05)

    thread = Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_run_now_waits_for_the_worker_even_with_the_periodic_pass_off(head_store) -> None:
    head_store.create_org("o1", "Org")
    config = _config()  # consolidation's periodic pass is off
    with _client(head_store, config) as client:
        pump = _pump_one(head_store, config)
        res = client.post("/v1/admin/consolidation/run?org_id=o1", headers=ADMIN)
        pump.join(timeout=10)
    assert res.status_code == 200
    body = res.json()
    assert body["orgs"] == ["o1"] and "consolidated" in body
    assert _jobs(head_store) == [("o1", "consolidate", "done")]


def test_slow_run_answers_202_and_status_follows_it(head_store, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "RUN_WAIT_SECONDS", 0.3)
    head_store.create_org("o1", "Org")
    config = _config()
    with _client(head_store, config) as client:
        res = client.post("/v1/admin/overview/run?org_id=o1", headers=ADMIN)
        assert res.status_code == 202
        status_url = res.json()["status_url"]
        queued = client.get(status_url, headers=ADMIN).json()
        assert queued["state"] == "queued" and queued["result"] is None

        _pump_one(head_store, config).join(timeout=10)
        done = client.get(status_url, headers=ADMIN).json()
        assert done["state"] == "done" and done["error"] is None


def test_job_status_is_operator_only_and_project_scoped(head_store, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "RUN_WAIT_SECONDS", 0.1)
    head_store.create_org("o1", "Org")
    head_store.create_org("o2", "Other")
    with _client(head_store, _config()) as client:
        job_id = client.post("/v1/admin/enrichment/run?org_id=o1", headers=ADMIN).json()["job_id"]
        assert client.get(f"/v1/admin/jobs/{job_id}?org_id=o1").status_code in (401, 403)
        wrong = client.get(f"/v1/admin/jobs/{job_id}?org_id=o2", headers=ADMIN)
        assert wrong.status_code == 404


@pytest.mark.parametrize("path", ["enrichment", "consolidation", "overview"])
def test_before_activation_run_now_stays_synchronous(head_store, path: str) -> None:
    head_store.create_org("o1", "Org")
    with head_store.transaction() as db:  # v0.7.9 writers still serving: no worker yet
        db.execute(text("UPDATE foundation_state SET phase='legacy'"))
    with _client(head_store, _config()) as client:
        res = client.post(f"/v1/admin/{path}/run?org_id=o1", headers=ADMIN)
    assert res.status_code == 200 and res.json()["orgs"] == ["o1"]
