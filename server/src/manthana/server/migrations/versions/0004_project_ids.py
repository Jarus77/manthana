"""Reserve project IDs across deletion. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0004_project_ids"
down_revision = "0004_founder_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    schema_name = target_schema(conn)
    schema = conn.dialect.identifier_preparer.quote_schema(schema_name)
    postgres = conn.dialect.name == "postgresql"
    previous = None
    if postgres:
        previous = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql(f"LOCK TABLE {schema}.org IN SHARE ROW EXCLUSIVE MODE")

    op.create_table(
        "project_id_registry",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("live_id", sa.String(), sa.ForeignKey(f"{schema_name}.org.id",
                                                       ondelete="SET NULL"), unique=True),
        schema=schema_name,
    )
    # Completed delete-org audits are evidence of IDs retired before this revision.
    deleted_org = ("data->'selector'->>'delete_org' = 'true'" if postgres else
                   "json_extract(data, '$.selector.delete_org') = 1")
    conn.exec_driver_sql(f"""
        INSERT INTO {schema}.project_id_registry (id)
        SELECT DISTINCT org_id FROM {schema}.purge_audit
        WHERE NOT dry_run AND deleted > 0 AND {deleted_org}
    """)
    conn.exec_driver_sql(f"""
        INSERT INTO {schema}.project_id_registry (id, live_id)
        SELECT id, id FROM {schema}.org WHERE TRUE ON CONFLICT (id) DO NOTHING
    """)

    # All writers, including v0.7.9, claim the permanent key in the creating transaction.
    if postgres:
        conn.exec_driver_sql(f"""
            CREATE FUNCTION {schema}.register_project_id() RETURNS trigger LANGUAGE plpgsql
            SET search_path TO pg_catalog, {schema}, pg_temp AS $$
            BEGIN
                INSERT INTO project_id_registry (id, live_id) VALUES (NEW.id, NEW.id);
                RETURN NULL;
            END; $$
        """)
        conn.exec_driver_sql(f"""
            CREATE TRIGGER register_project_id AFTER INSERT ON {schema}.org
            FOR EACH ROW EXECUTE FUNCTION {schema}.register_project_id()
        """)
        conn.execute(sa.text("SELECT pg_catalog.set_config('lock_timeout', :v, true)"),
                     {"v": previous})
    else:
        conn.exec_driver_sql(f"""
            CREATE TRIGGER {schema}.register_project_id AFTER INSERT ON org BEGIN
                SELECT RAISE(ABORT, 'project ID is reserved')
                    WHERE EXISTS (SELECT 1 FROM project_id_registry WHERE id=NEW.id);
                INSERT INTO project_id_registry (id, live_id) VALUES (NEW.id, NEW.id);
            END
        """)


def downgrade() -> None:
    raise SchemaMismatch("Dropping reserved project IDs would re-enable old credentials")
