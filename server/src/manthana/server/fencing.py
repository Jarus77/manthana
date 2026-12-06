"""Publish pass effects exactly once, under a job lease when there is one.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlmodel import Session as DBSession

    from .jobs import JobLease, JobQueue
    from .store import ServerStore

#: Returned instead of an effect's result when this job published the item before.
ALREADY_PUBLISHED = object()

# fence(org_id, item_key, effect) runs effect(db) in one transaction and returns its
# result, or ALREADY_PUBLISHED when the same job already published that item.
Fence = Callable[[str, str, Callable[["DBSession"], object]], object]


def plain_fence(store: ServerStore) -> Fence:
    """Direct Python callers: one transaction per item, no lease."""

    def fence(org_id: str, item_key: str, effect: Callable[[DBSession], object]) -> object:
        with store.transaction() as db:
            return effect(db)

    return fence


def lease_fence(store: ServerStore, queue: JobQueue, lease: JobLease) -> Fence:
    """Worker callers: publish only while this worker owns the lease, at most once
    per item. ``LeaseLost`` propagates, so a stale worker stops publishing."""

    def fence(org_id: str, item_key: str, effect: Callable[[DBSession], object]) -> object:
        with store.transaction() as db:
            if not queue.record_receipt(db, lease, item_key, org_id=org_id):
                return ALREADY_PUBLISHED
            return effect(db)

    return fence


__all__ = ["ALREADY_PUBLISHED", "Fence", "lease_fence", "plain_fence"]
