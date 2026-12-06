"""Track raw object keys before publication. SPDX-License-Identifier: AGPL-3.0-or-later"""

import sqlalchemy as sa
from alembic import op
from manthana.server.migrations.runner import SchemaMismatch, target_schema

revision = "0007_raw_intents"
down_revision = "0006_receipt_owners"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = target_schema(op.get_bind())
    op.create_table(
        "raw_upload_intent",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("org_id", sa.String(), nullable=False, index=True),
        sa.Column("compaction_id", sa.String(), nullable=False, index=True),
        sa.Column("object_key", sa.String(), nullable=False),
        schema=schema,
    )


def downgrade() -> None:
    raise SchemaMismatch("Raw upload intents must be retained for purge")
