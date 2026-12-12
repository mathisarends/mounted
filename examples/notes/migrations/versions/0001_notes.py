"""Introduce the owner-scoped notes table."""

import sqlalchemy as sa
from alembic import op

revision = "0001_notes"
down_revision = None


def upgrade():
    connection = sa.inspect(op.get_bind())
    if connection.has_table("mounted_notes"):
        # Adopt the original demo schema without replacing existing rows.
        columns = {c["name"] for c in connection.get_columns("mounted_notes")}
        primary = connection.get_pk_constraint("mounted_notes")["constrained_columns"]
        if columns != {"id", "owner", "title", "text"} or primary != ["id"]:
            raise RuntimeError("Unexpected existing mounted_notes schema")
        return
    op.create_table(
        "mounted_notes",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("owner", sa.String, nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("text", sa.Text, nullable=False),
    )
    op.create_index("ix_mounted_notes_owner", "mounted_notes", ["owner"])


def downgrade():
    op.drop_table("mounted_notes")
