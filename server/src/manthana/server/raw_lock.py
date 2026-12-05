"""Serialize raw publication and deletion for one tenant across short transactions.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from weakref import WeakValueDictionary

from filelock import FileLock
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

# In-memory databases are confined to their engine/process.
_memory_locks: WeakValueDictionary[tuple[Engine, str], RLock] = WeakValueDictionary()
_registry_lock = RLock()


@contextmanager
def raw_scope(engine: Engine, org_id: str) -> Iterator[Connection | Engine]:
    digest = hashlib.sha256(org_id.encode()).digest()
    if engine.dialect.name == "postgresql":
        # Keep only the tenant advisory lock across blob I/O. A contender
        # releases its pool connection while waiting so other tenants can write.
        params = {"key": int.from_bytes(digest[:8], "big", signed=True)}
        while True:
            with engine.connect() as conn:
                if conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), params):
                    try:
                        conn.commit()
                        yield conn
                    finally:
                        try:
                            conn.rollback()
                            conn.execute(text("SELECT pg_advisory_unlock(:key)"), params)
                            conn.commit()
                        except BaseException:
                            conn.invalidate()  # Never return a locked session to the pool.
                            raise
                    return
            time.sleep(0.05)

    with engine.connect() as conn:
        filename = next(row.file for row in conn.exec_driver_sql("PRAGMA database_list")
                        if row.name == "main")
    if filename:
        path = Path(filename).resolve()
        lock = FileLock(path.with_name(f"{path.name}.raw-{digest.hex()}.lock"),
                        mode=0o600, fallback_to_soft=False)
    else:
        with _registry_lock:
            lock = _memory_locks.setdefault((engine, org_id), RLock())
    with lock:
        yield engine
