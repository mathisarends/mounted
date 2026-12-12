"""Run application-owned Alembic revisions on an explicitly supplied engine."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine


async def migrate(
    engine: AsyncEngine, directory: Path, revision: str = "head", *, downgrade: bool = False
):
    config = Config()
    config.set_main_option("script_location", str(directory).replace("%", "%%"))

    def run(connection):
        config.attributes["connection"] = connection
        operation = command.downgrade if downgrade else command.upgrade
        operation(config, revision)

    async with engine.begin() as connection:
        await connection.run_sync(run)
