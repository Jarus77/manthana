"""Alembic entry point for CLI and in-process upgrades.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import os
from contextlib import nullcontext

from alembic import context
from alembic.util import CommandError
from manthana.server.migrations.runner import (
    SchemaMismatch,
    _lock,
    inspect_state,
    prepare_upgrade,
    target_schema,
)
from sqlalchemy import Connection, create_engine
from sqlalchemy.pool import NullPool


def run(conn: Connection) -> None:
    context.configure(
        connection=conn, transactional_ddl=True, version_table_schema=target_schema(conn)
    )
    scripts = context.script
    ctx = context.get_context()
    read_only = bool(ctx.opts.get("dont_mutate"))
    # Programmatic commands have no CLI options. Upgrade and downgrade both
    # set destination_rev, but Alembic gives their migration callbacks distinct names.
    if not read_only and getattr(ctx.opts.get("fn"), "__name__", None) != "upgrade":
        raise SchemaMismatch("Use upgrade or current with the server migration environment")
    if not cfg.attributes.get("migration_lock_held"):
        _lock(conn, read_only=read_only)
    if read_only:
        current, _ = inspect_state(conn, scripts)
        if cfg.cmd_opts and cfg.cmd_opts.verbose:
            # Alembic's verbose CLI banner includes the URL and its query values.
            if (
                getattr(cfg.cmd_opts, "check_heads", False)
                and current != scripts.get_current_head()
            ):
                raise CommandError("Database is not on all head revisions")
            if current is not None:
                revision = scripts.get_revision(current)
                assert revision is not None
                cfg.print_stdout(revision.cmd_format(verbose=True))
        else:
            context.run_migrations()
        return
    target = ctx.opts.get("destination_rev")
    if not isinstance(target, str):
        raise SchemaMismatch("Use an upgrade target for server migrations")
    with conn.begin_nested() if supplied is not None else nullcontext():
        expected = prepare_upgrade(conn, scripts, ctx, target)
        context.run_migrations()
        if ctx.get_current_heads() != (expected,):
            raise SchemaMismatch("Upgrade did not reach the requested revision")
        cfg.attributes["result"] = expected


cfg = context.config
if context.is_offline_mode():
    raise SchemaMismatch("Adoption requires an online database connection")
if cfg.cmd_opts and cfg.cmd_opts.cmd[0].__name__ not in ("upgrade", "current"):
    raise SchemaMismatch("Use upgrade or current with the server migration environment")
supplied = cfg.attributes.get("connection")
if supplied is not None:
    run(supplied)
else:
    try:
        engine = create_engine(
            os.environ["MANTHANA_SERVER_DB_URL"], poolclass=NullPool, hide_parameters=True
        )
    except Exception:
        # Dialect and driver configuration errors can include the entire URL.
        raise CommandError("Could not configure the engine from MANTHANA_SERVER_DB_URL") from None
    try:
        with engine.begin() as connection:
            run(connection)
    finally:
        engine.dispose()
