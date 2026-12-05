"""Alembic entry point for CLI and in-process upgrades.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import os

from alembic import context
from manthana.server.migrations.runner import SchemaMismatch, _lock, inspect_state, prepare_upgrade
from sqlalchemy import Connection, create_engine
from sqlalchemy.pool import NullPool


def run(conn: Connection) -> None:
    # Explicitly qualify Alembic's ledger. PostgreSQL's search_path may also
    # expose a different application's ledger in a lower-priority schema.
    schema = None
    if conn.dialect.name == "postgresql":
        schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
        if schema is None:
            raise SchemaMismatch("Missing target schema")
    context.configure(connection=conn, transactional_ddl=True, version_table_schema=schema)
    scripts = context.script
    ctx = context.get_context()
    if ctx.opts.get("dont_mutate"):
        inspect_state(conn, scripts)
        context.run_migrations()
        return
    target = ctx.opts.get("destination_rev")
    if not isinstance(target, str):
        raise SchemaMismatch("Use an upgrade target for server migrations")
    expected = prepare_upgrade(conn, scripts, ctx, target)
    context.run_migrations()
    if ctx.get_current_heads() != (expected,):
        raise SchemaMismatch("Upgrade did not reach the requested revision")
    context.config.attributes["result"] = expected


cfg = context.config
if context.is_offline_mode():
    raise SchemaMismatch("Adoption requires an online database connection")
if cfg.cmd_opts and cfg.cmd_opts.cmd[0].__name__ not in ("upgrade", "current"):
    raise SchemaMismatch("Use upgrade or current with the server migration environment")
supplied = cfg.attributes.get("connection")
if supplied is not None:
    if not cfg.attributes.get("migration_lock_held"):
        _lock(supplied)
    with supplied.begin_nested():
        run(supplied)
else:
    engine = create_engine(os.environ["MANTHANA_SERVER_DB_URL"], poolclass=NullPool)
    try:
        with engine.begin() as connection:
            _lock(connection)
            run(connection)
    finally:
        engine.dispose()
