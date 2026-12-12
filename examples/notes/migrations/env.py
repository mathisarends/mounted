from alembic import context

from examples.notes import metadata

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=metadata,
    version_table="mounted_notes_version",
)
with context.begin_transaction():
    context.run_migrations()
