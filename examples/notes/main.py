"""Configure the example with an external issuer's RSA public key."""

import asyncio
import os
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from mounted.auth import JWT
from mounted.sqlalchemy import Database

from . import create_app, metadata


def database_url():
    return os.environ["MOUNTED_DATABASE_URL"]


async def initialize():
    engine = create_async_engine(database_url())
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(initialize())
else:
    app = create_app(
        Database(database_url),
        JWT(
            key=Path(os.environ["MOUNTED_PUBLIC_KEY_FILE"]).read_bytes(),
            algorithm="RS256",
            issuer=os.environ["MOUNTED_ISSUER"],
            audience=os.environ["MOUNTED_AUDIENCE"],
        ),
    )
