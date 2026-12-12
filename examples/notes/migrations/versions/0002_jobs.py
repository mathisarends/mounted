"""Install the transactional outbox and the example activity projection."""

import sqlalchemy as sa
from alembic import op

revision = "0002_jobs"
down_revision = "0001_notes"


def upgrade():
    op.create_table(
        "mounted_outbox",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("due", sa.Float, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("lease", sa.Uuid),
        sa.Column("failed", sa.Boolean, nullable=False),
    )
    op.create_index("ix_mounted_outbox_due", "mounted_outbox", ["due"])
    op.create_table(
        "mounted_activity",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("owner", sa.String, nullable=False),
        sa.Column("action", sa.String, nullable=False),
    )


def downgrade():
    op.drop_table("mounted_activity")
    op.drop_table("mounted_outbox")
