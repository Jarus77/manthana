"""Server database engine + schema initialization.

SQLite for dev/tests, Postgres for production (same SQLModel models). pgvector is
reserved for the cross-engineer skill miner (a later scope), not needed by the
founder query, which is plain SQL over released compactions.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.pool import QueuePool
from sqlalchemy.util import asbool

MEMORY_URLS = {"sqlite://", "sqlite:///:memory:"}
_PSYCOPG = "postgresql+psycopg"


def normalize_postgres_url(db_url: str) -> URL:
    """A PostgreSQL URL on psycopg 3, the only Postgres driver Manthana ships with."""
    url = make_url(db_url)
    if url.drivername in ("postgresql", "postgres", _PSYCOPG):
        return url.set(drivername=_PSYCOPG)
    raise ValueError("Use a postgresql:// URL; Manthana connects through psycopg 3")


def _sqlite_fk(dbapi_conn: Any, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def _existing_sqlite_file(
    dialect: Any, _record: Any, args: list[Any], options: dict[str, Any]
) -> sqlite3.Connection | None:
    # SQLAlchemy may reuse these arguments for subsequent physical connections.
    filename = args[0]
    if filename and filename != ":memory:":
        uri = Path(filename).absolute().as_uri() + "?mode=rw"
        return dialect.connect(uri, *args[1:], **(options | {"uri": True}))
    return None


def create_db_engine(db_url: str, *, existing_only: bool = False) -> Engine:
    if db_url in MEMORY_URLS:
        # The database lives on one connection. Lend it to one session at a time
        # so a concurrent checkout cannot commit or roll back another session.
        engine = create_engine(
            "sqlite://", hide_parameters=True, connect_args={"check_same_thread": False},
            poolclass=QueuePool, pool_size=1, max_overflow=0,
        )
    elif db_url.startswith("sqlite"):
        url = make_url(db_url)
        native_uri = asbool(url.query.get("uri", "false")) and (
            url.database or ""
        ).startswith("file:")
        if existing_only and native_uri and url.query.get("mode") in (None, "rwc"):
            url = url.update_query_dict({"mode": "rw"})
        # Bound contention between queue/API writers and preserve an explicit URI timeout.
        if "timeout" not in url.query:
            url = url.update_query_dict({"timeout": "5"})
        engine = create_engine(url, hide_parameters=True, connect_args={"check_same_thread": False})
        if existing_only and not native_uri:
            event.listen(engine, "do_connect", _existing_sqlite_file)
    elif db_url.startswith(("postgresql://", "postgres://")):
        engine = create_engine(normalize_postgres_url(db_url), hide_parameters=True)
    else:
        engine = create_engine(db_url, hide_parameters=True)
    if db_url.startswith("sqlite"):
        event.listen(engine, "connect", _sqlite_fk)
    return engine


__all__ = ["MEMORY_URLS", "create_db_engine", "normalize_postgres_url"]
