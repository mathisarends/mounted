"""Alembic operations on the application's own migration directory."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncEngine

from .sqlalchemy import Database


def configuration(directory: Path) -> Config:
    config = Config()
    config.set_main_option("script_location", str(directory).replace("%", "%%"))
    return config


def require_current(connection, directory: Path) -> None:
    heads = ScriptDirectory.from_config(configuration(directory)).get_heads()
    applied = MigrationContext.configure(connection).get_current_heads()
    if not heads or set(applied) != set(heads):
        raise RuntimeError("Database revisions differ. Run mounted db module:app upgrade head.")


async def migrate(
    engine: AsyncEngine, directory: Path, revision: str = "head", *, downgrade: bool = False
):
    config = configuration(directory)

    def run(connection):
        config.attributes["connection"] = connection
        operation = command.downgrade if downgrade else command.upgrade
        operation(config, revision)

    async with engine.begin() as connection:
        await connection.run_sync(run)


async def run_command(plan, args):
    databases = [
        node.declaration
        for node in plan.plugins
        if isinstance(node.declaration, Database) and node.declaration.migrations is not None
    ]
    if len(databases) != 1:
        raise ValueError("Configure one Database with a migrations directory")
    (database,) = databases
    directory = database.migrations
    engine = database.create_engine()
    try:
        if args.action in ("upgrade", "downgrade"):
            await migrate(engine, directory, args.revision, downgrade=args.action == "downgrade")
            return
        config = configuration(directory)

        def run(connection):
            config.attributes["connection"] = connection
            if args.action == "check":
                require_current(connection, directory)
            if args.action == "revision":
                command.revision(config, message=args.message, autogenerate=args.autogenerate)
            else:
                getattr(command, args.action)(config)

        async with engine.begin() as connection:
            await connection.run_sync(run)
    finally:
        await engine.dispose()
