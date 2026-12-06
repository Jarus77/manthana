"""Durable job scheduler and worker process. SPDX-License-Identifier: AGPL-3.0-or-later"""

import signal
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack
from threading import Thread, current_thread, main_thread
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

from .config import ServerConfig
from .jobs import FoundationInactive, JobLease, JobQueue, LeaseLost, open_queue
from .pass_jobs import dispatch as dispatch
from .storage import ObjectStore, make_object_store
from .store import ServerStore

HEARTBEAT_SECONDS = 20
_IDLE_SECONDS = 1


def schedule_due(queue: JobQueue, config: ServerConfig, now: float | None = None) -> None:
    """Use the database clock in production and advance only enabled system schedules."""
    passes = (
        ("enrich", config.enable_enrichment, config.enrich_interval_seconds),
        ("consolidate", config.enable_consolidation, config.consolidate_interval_seconds),
        ("overview", config.enable_project_overview, config.overview_interval_seconds),
    )
    for kind, enabled, interval in passes:
        if enabled:
            try:
                queue.schedule_due(None, kind, interval, {}, now=now, coalesce_outstanding=True)
            except FoundationInactive:
                return


def _handle(
    queue: JobQueue, lease: JobLease, store: ServerStore, config: ServerConfig,
    blobs: ObjectStore, stopping: Callable[[], bool],
) -> bool:
    # Only the supervisor renews and settles the claim. A blocked provider cannot
    # delay SIGTERM, and any late handler writes must pass guard() in their transaction.
    result: Future[dict[str, Any]] = Future()

    def invoke() -> None:
        try:
            result.set_result(dispatch(lease, store, config, blobs))
        except BaseException as exc:
            result.set_exception(exc)

    handler = Thread(target=invoke, name="manthana-job", daemon=True)
    if stopping():
        # SIGTERM arrived while claiming: nothing ran, so the attempt is not spent.
        queue.release(lease)
        return False
    if not stopping():
        handler.start()
        next_renewal = monotonic() + HEARTBEAT_SECONDS
        while handler.is_alive() and not stopping():
            handler.join(timeout=min(_IDLE_SECONDS, HEARTBEAT_SECONDS))
            if handler.is_alive() and monotonic() >= next_renewal and not stopping():
                if not queue.renew(lease):
                    raise LeaseLost("Worker lost its lease during dispatch")
                next_renewal = monotonic() + HEARTBEAT_SECONDS
    if stopping():
        queue.fail(lease, "cancelled")
        return False
    try:
        counts = result.result()
        if counts.get("_finished") is True:
            return True  # the handler settled the job in its own fenced transaction
        return queue.finish(lease, counts)
    except Exception:
        queue.fail(lease, "failed")
        return False


def run_worker(config: ServerConfig, *, once: bool = False) -> int:
    config.require_process_role("worker")
    stopping = False

    def terminate(signum, frame) -> None:
        nonlocal stopping
        stopping = True

    with ExitStack() as cleanup:
        if current_thread() is main_thread():
            previous = signal.signal(signal.SIGTERM, terminate)
            if previous is not None:
                cleanup.callback(signal.signal, signal.SIGTERM, previous)
        store = ServerStore.open(config.db_url)
        cleanup.callback(store.engine.dispose)
        queue = open_queue(store.engine)
        cleanup.enter_context(queue.worker_slot())
        blobs = make_object_store(config)
        worker_id = uuid4().hex
        while not stopping:
            schedule_due(queue, config)
            if stopping:
                break
            lease = queue.claim(worker_id)
            if lease is None:
                if once:
                    break
                sleep(_IDLE_SECONDS)
                continue
            try:
                ok = _handle(queue, lease, store, config, blobs, lambda: stopping)
            except LeaseLost:
                # Release the process slot even if the stale provider call never returns.
                return 1
            if once:
                return 0 if ok or stopping else 1
    return 0
