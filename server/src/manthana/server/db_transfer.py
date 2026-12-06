"""Offline transfer of a SQLite installation into an empty PostgreSQL database.

The source is never written. It is copied with SQLite's backup API into a private
snapshot, and the snapshot is upgraded and activated. The destination is checked
empty, built at head and filled in one transaction on one connection, then every
retained table is verified by row count and a canonical per-row hash before
commit. Any failure rolls the destination back to empty, so a retry starts clean.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, MetaData, Table, create_engine, text
from sqlalchemy import types as sqltypes
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from .db import MEMORY_URLS, create_db_engine, normalize_postgres_url
from .directory import activate_foundation
from .identity import InvalidLegacyIdentities
from .migrations.runner import (
    SchemaMismatch,
    _config,
    _lock,
    inspect_state,
    migrate,
    require_head_connection,
    target_schema,
    upgrade_connection,
)
from .store import ServerStore

BATCH = 500
LEDGER = "alembic_version"
# Rows a fresh head schema seeds for itself. The source's copies replace them.
SEEDED = frozenset({"foundation_bootstrap", "foundation_state"})
_DELETES_GATE = "MANTHANA_PROJECT_ID_MIGRATION"

Kind = Literal["json", "bool", "float", "int", "text"]


class TransferError(RuntimeError):
    """A refusal or failure. The message never contains a URL or a credential."""


@dataclass(frozen=True)
class _Table:
    name: str
    columns: tuple[str, ...]
    kinds: tuple[Kind, ...]
    pk: tuple[int, ...]  # positions of the primary-key columns


def _source_path(source: str) -> Path:
    if source in MEMORY_URLS:
        raise TransferError("The source must be a SQLite database file")
    url = make_url(source)
    if url.get_backend_name() != "sqlite" or not url.database:
        raise TransferError("The source must be a sqlite:/// file URL")
    path = Path(url.database).expanduser()
    if not path.is_file():
        raise TransferError("The source database file does not exist")
    return path.resolve()


@contextmanager
def _worker_stopped(path: Path) -> Iterator[None]:
    """Hold the source's worker slot, so no worker starts while the copy runs."""
    lock_path = Path(f"{path}.worker.lock")
    if not lock_path.exists():
        yield
        return
    with lock_path.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TransferError(
                "A worker is still running against the source. Stop it first") from None
        yield


@contextmanager
def _snapshot(path: Path) -> Iterator[Path]:
    """A private, consistent copy of the source, WAL included, removed afterwards."""
    workdir = Path(tempfile.mkdtemp(prefix="manthana-transfer-"))
    try:
        copy = workdir / "snapshot.db"
        source = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(copy)
            try:
                source.backup(target)
            finally:
                target.close()
        except sqlite3.DatabaseError:
            raise TransferError("The source is not a readable SQLite database") from None
        finally:
            source.close()
        yield copy
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@contextmanager
def _deletes_drained() -> Iterator[None]:
    # The source is offline, so no project deletion can still be in flight.
    previous = os.environ.get(_DELETES_GATE)
    os.environ.setdefault(_DELETES_GATE, "deletes-drained")
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(_DELETES_GATE, None)


def _prepare(snapshot: Path) -> str:
    """Upgrade and activate the snapshot; return its revision. Refuse live job leases."""
    engine = create_db_engine(f"sqlite:///{snapshot}", existing_only=True)
    try:
        with _deletes_drained():
            revision = migrate(engine)
        activate_foundation(ServerStore(engine))
        with engine.connect() as conn:
            leased = conn.execute(text(
                "SELECT count(*) FROM jobs WHERE state='running' AND available_at > :now"
            ), {"now": time.time()}).scalar_one()
        if leased:
            raise TransferError("A job still holds a worker lease. Stop the worker and retry")
        return revision
    finally:
        engine.dispose()


def _kind(column_type: Any) -> Kind:
    if isinstance(column_type, sqltypes.JSON):
        return "json"
    if isinstance(column_type, sqltypes.Boolean):
        return "bool"
    if isinstance(column_type, sqltypes.Float):
        return "float"
    if isinstance(column_type, sqltypes.Integer):
        return "int"
    if isinstance(column_type, sqltypes.String):
        return "text"
    raise TransferError(f"Unsupported column type {column_type!r}")


def _plan(conn: Connection, schema: str, source: sqlite3.Connection) -> list[_Table]:
    """Destination tables in foreign-key order, checked against the snapshot's."""
    metadata = MetaData(schema=schema)
    metadata.reflect(conn)
    found = {t.name for t in metadata.sorted_tables} - {LEDGER}
    wanted = {r[0] for r in source.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )} - {LEDGER}
    if found != wanted:
        raise TransferError("The source and destination schemas differ")
    plan = []
    for table in metadata.sorted_tables:
        if table.name == LEDGER:
            continue
        plan.append(_describe(table, source))
    return plan


def _describe(table: Table, source: sqlite3.Connection) -> _Table:
    names = tuple(c.name for c in table.columns)
    source_names = {r[1] for r in source.execute(f'PRAGMA table_info("{table.name}")')}
    if set(names) != source_names:
        raise TransferError(f"Columns differ for {table.name}")
    pk = tuple(names.index(c.name) for c in table.primary_key.columns)
    if not pk:
        raise TransferError(f"{table.name} has no primary key")
    return _Table(table.name, names, tuple(_kind(c.type) for c in table.columns), pk)


def _bad(table: _Table, i: int, problem: str) -> TransferError:
    return TransferError(f"{table.name}.{table.columns[i]} {problem}")


def _to_target(table: _Table, row: tuple[Any, ...]) -> dict[str, Any]:
    """SQLite's stored values as the destination's types, refusing any lossy cast."""
    out: dict[str, Any] = {}
    for i, (kind, value) in enumerate(zip(table.kinds, row, strict=True)):
        if isinstance(value, bytes):
            raise _bad(table, i, "holds binary data the destination cannot store")
        if value is None:
            pass
        elif kind == "bool":
            if value not in (0, 1):
                raise _bad(table, i, "holds a non-boolean value")
            value = bool(value)
        elif kind == "float":
            if not isinstance(value, int | float):
                raise _bad(table, i, "holds a non-numeric value")
            value = float(value)
        elif kind == "int":
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            if not isinstance(value, int):
                raise _bad(table, i, "holds a non-integer value")
        elif not isinstance(value, str):
            raise _bad(table, i, "holds a non-text value")
        out[f"p{i}"] = value
    return out


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _copy(conn: Connection, schema: str, table: _Table, source: sqlite3.Connection) -> int:
    columns = ", ".join(_quote(c) for c in table.columns)
    values = ", ".join(
        f"CAST(:p{i} AS json)" if kind == "json" else f":p{i}"
        for i, kind in enumerate(table.kinds)
    )
    insert = text(f"INSERT INTO {_quote(schema)}.{_quote(table.name)} ({columns}) "
                  f"VALUES ({values})")
    cursor = source.execute(f"SELECT {columns} FROM {_quote(table.name)}")
    copied = 0
    while batch := cursor.fetchmany(BATCH):
        try:
            conn.execute(insert, [_to_target(table, row) for row in batch])
        except DBAPIError as exc:  # e.g. a NUL character Postgres text cannot hold
            raise _redacted(f"Copying {table.name}", exc) from None
        copied += len(batch)
    return copied


def _canon(kind: Kind, value: Any) -> Any:
    if value is None:
        return None
    if kind == "json":
        return json.dumps(json.loads(value), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
    if kind == "bool":
        return bool(value)
    if kind == "float":
        value = float(value)
        return repr(value) if math.isnan(value) or math.isinf(value) else value
    if kind == "int":
        return int(value)
    return value


def _digest(table: _Table, rows: Iterator[tuple[Any, ...]]) -> tuple[int, str]:
    """Row count and an order-independent hash: rows sorted by canonical primary key."""
    keyed = []
    for row in rows:
        values = [_canon(k, v) for k, v in zip(table.kinds, row, strict=True)]
        key = json.dumps([values[i] for i in table.pk], ensure_ascii=False)
        body = json.dumps(values, ensure_ascii=False, sort_keys=True)
        keyed.append((key, hashlib.sha256(body.encode()).hexdigest()))
    keyed.sort()
    digest = hashlib.sha256()
    for key, row_hash in keyed:
        digest.update(f"{key}\0{row_hash}\n".encode())
    return len(keyed), digest.hexdigest()


def _verify(conn: Connection, schema: str, plan: list[_Table],
            source: sqlite3.Connection) -> None:
    require_head_connection(conn)
    phase = conn.execute(text("SELECT phase FROM foundation_state WHERE id=1")).scalar_one()
    if phase != "active":
        raise TransferError("The destination did not arrive activated")
    for table in plan:
        names = ", ".join(_quote(c) for c in table.columns)
        mine = ", ".join(f"CAST({_quote(c)} AS text)" if k == "json" else _quote(c)
                         for c, k in zip(table.columns, table.kinds, strict=True))
        expected = _digest(table, iter(source.execute(f"SELECT {names} FROM {_quote(table.name)}")))
        actual = _digest(table, iter(conn.exec_driver_sql(
            f"SELECT {mine} FROM {_quote(schema)}.{_quote(table.name)}").tuples()))
        if expected != actual:
            raise TransferError(f"Verification failed for {table.name}")


def _reseed_sequences(conn: Connection, schema: str) -> None:
    owned = conn.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema=:s AND (column_default LIKE 'nextval(%' OR is_identity='YES')"
    ), {"s": schema}).all()
    for table, column in owned:
        qualified = f"{_quote(schema)}.{_quote(table)}"
        conn.execute(text(
            f"SELECT setval(pg_get_serial_sequence(:t, :c), "
            f"COALESCE((SELECT max({_quote(column)}) FROM {qualified}), 1), "
            f"(SELECT max({_quote(column)}) FROM {qualified}) IS NOT NULL)"
        ), {"t": qualified, "c": column})


def _require_empty(conn: Connection) -> None:
    scripts = ScriptDirectory.from_config(_config())
    try:
        current, adopted = inspect_state(conn, scripts)
    except SchemaMismatch:
        current, adopted = "unknown", False
    if current is not None or adopted:
        raise TransferError("The destination schema is not empty")


def _set_user_triggers(conn: Connection, schema: str, plan: list[_Table], enabled: bool) -> None:
    # Copied rows already carry what the triggers would derive (registry, journal).
    verb = "ENABLE" if enabled else "DISABLE"
    for table in plan:
        conn.exec_driver_sql(f"ALTER TABLE {_quote(schema)}.{_quote(table.name)} "
                             f"{verb} TRIGGER USER")


def _fill(conn: Connection, revision: str, source: sqlite3.Connection) -> dict[str, int]:
    """Everything after the destination is known to be empty, in its one transaction."""
    schema = target_schema(conn)
    if upgrade_connection(conn, "head") != revision:
        raise TransferError("The source and destination are at different revisions")
    plan = _plan(conn, schema, source)
    for table in plan:
        has_rows = conn.exec_driver_sql(
            f"SELECT EXISTS (SELECT 1 FROM {_quote(schema)}.{_quote(table.name)})").scalar_one()
        if has_rows and table.name not in SEEDED:
            raise TransferError(f"A fresh destination unexpectedly seeded {table.name}")
    for name in SEEDED:
        conn.exec_driver_sql(f"DELETE FROM {_quote(schema)}.{_quote(name)}")
    _set_user_triggers(conn, schema, plan, enabled=False)
    copied = {t.name: _copy(conn, schema, t, source) for t in plan}
    _set_user_triggers(conn, schema, plan, enabled=True)
    _reseed_sequences(conn, schema)
    _verify(conn, schema, plan, source)
    return copied


def _redacted(stage: str, exc: BaseException) -> TransferError:
    code = getattr(getattr(exc, "orig", exc), "sqlstate", None)
    suffix = f", SQLSTATE {code}" if code else ""
    return TransferError(f"{stage} failed ({type(exc).__name__}{suffix})")


def copy_sqlite_to_postgres(source: str, destination: str) -> dict[str, int]:
    """Copy a stopped SQLite installation into an empty Postgres schema.

    Returns the number of rows copied per table. Raises ``TransferError``.
    """
    path = _source_path(source)
    try:
        target_url = normalize_postgres_url(destination)
    except Exception:
        raise TransferError("The destination must be a PostgreSQL URL") from None
    try:
        import psycopg  # noqa: F401
    except ImportError:
        raise TransferError("Install manthana-server[postgres] for the PostgreSQL driver") from None

    stage = "Reading the source"
    with _worker_stopped(path), _snapshot(path) as snapshot:
        try:
            stage = "Upgrading the snapshot"
            revision = _prepare(snapshot)
            stage = "Connecting to the destination"
            engine: Engine = create_engine(target_url, hide_parameters=True, poolclass=NullPool)
            reader = sqlite3.connect(f"{snapshot.as_uri()}?mode=ro", uri=True)
            try:
                with engine.connect() as conn, conn.begin():
                    stage = "Checking the destination"
                    target_schema(conn)
                    conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                    _lock(conn)  # held through commit: no second transfer interleaves
                    _require_empty(conn)
                    stage = "Copying"
                    return _fill(conn, revision, reader)
            finally:
                reader.close()
                engine.dispose()
        except TransferError:
            raise
        except InvalidLegacyIdentities as exc:
            raise TransferError(f"Activating the snapshot failed. {exc}") from None
        except SchemaMismatch as exc:
            raise TransferError(f"{stage} refused: {exc}") from None
        except Exception as exc:
            raise _redacted(stage, exc) from None


__all__ = ["BATCH", "TransferError", "copy_sqlite_to_postgres"]
