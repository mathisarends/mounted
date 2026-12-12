"""Configure the example with an external issuer's RSA public key."""

import asyncio
import os

from sqlalchemy.ext.asyncio import create_async_engine

from mounted.auth import JWT
from mounted.sqlalchemy import Database
from mounted.telemetry import Telemetry

from . import create_app, metadata
from .settings import NotesSettings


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
    settings = NotesSettings.load()
    app = create_app(
        Database(settings.database_url.get_secret_value),
        JWT(
            key=settings.public_key_file.read_bytes(),
            algorithm="RS256",
            issuer=settings.issuer,
            audience=settings.audience,
        ),
        docs=settings.docs,
        plugins=[settings.service()],
    )
    app.add_middleware(Telemetry)
