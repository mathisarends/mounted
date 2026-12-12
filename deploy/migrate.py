"""Apply migrations as the database owner and grant runtime access only to app tables."""

import asyncio
import os
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from mounted.migrations import migrate


async def run():
    engine = create_async_engine(os.environ["MOUNTED_DATABASE_URL"])
    try:
        await migrate(engine, Path(__file__).parent.parent / "examples/notes/migrations")
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON mounted_notes, mounted_outbox TO notes_api"
            )
            await connection.exec_driver_sql(
                "GRANT SELECT, INSERT ON mounted_activity TO notes_api"
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
