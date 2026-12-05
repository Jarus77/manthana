"""Durable pass handlers. SPDX-License-Identifier: AGPL-3.0-or-later"""

from collections.abc import Callable
from typing import Any

from .config import ServerConfig
from .jobs import JobLease
from .storage import ObjectStore
from .store import ServerStore

# Pass owners register their lease-aware run_<kind>_job implementations here.
Handler = Callable[[JobLease, ServerStore, ServerConfig, ObjectStore], dict[str, Any]]
HANDLERS: dict[str, Handler] = {}


def dispatch(
    lease: JobLease, store: ServerStore, config: ServerConfig, blobs: ObjectStore
) -> dict[str, Any]:
    if lease.org_id is None and lease.payload:
        raise ValueError("System jobs cannot carry tenant data")
    if lease.payload.get("org_id", lease.org_id) != lease.org_id:
        raise ValueError("Job payload must match the leased project")
    return HANDLERS[lease.kind](lease, store, config, blobs)
