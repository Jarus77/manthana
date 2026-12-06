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


def _register_builtin_handlers() -> None:
    from .consolidate import run_consolidate_job
    from .enrich.enricher import run_enrich_job
    from .mining import run_mine_job
    from .overview import run_overview_job

    HANDLERS.setdefault("enrich", run_enrich_job)
    HANDLERS.setdefault("consolidate", run_consolidate_job)
    HANDLERS.setdefault("overview", run_overview_job)
    HANDLERS.setdefault("mine", run_mine_job)


_register_builtin_handlers()


def _system_pass_enabled(kind: str, config: ServerConfig) -> bool:
    flags = {
        "enrich": config.enable_enrichment,
        "consolidate": config.enable_consolidation,
        "overview": config.enable_project_overview,
    }
    return flags.get(kind, True)


def dispatch(
    lease: JobLease, store: ServerStore, config: ServerConfig, blobs: ObjectStore
) -> dict[str, Any]:
    if lease.org_id is None and lease.payload:
        raise ValueError("System jobs cannot carry tenant data")
    if lease.payload.get("org_id", lease.org_id) != lease.org_id:
        raise ValueError("Job payload must match the leased project")
    # A periodic pass queued before the operator turned it off must not run.
    # Tenant-scoped admin one-shots carry an org and always run.
    if lease.org_id is None and not _system_pass_enabled(lease.kind, config):
        return {}
    return HANDLERS[lease.kind](lease, store, config, blobs)
