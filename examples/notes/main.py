"""Configure the example with an external issuer's RSA public key."""

import asyncio
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from mounted import Inject
from mounted.auth import JWT
from mounted.jobs import outbox
from mounted.migrations import migrate
from mounted.security import Protection
from mounted.sqlalchemy import Database
from mounted.telemetry import Telemetry

from . import create_app
from .settings import NotesSettings


def database_url():
    return os.environ["MOUNTED_DATABASE_URL"]


async def initialize():
    engine = create_async_engine(database_url())
    try:
        await migrate(engine, Path(__file__).with_name("migrations"))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(initialize())
else:
    settings = NotesSettings.load()
    auth = JWT(
        key=settings.public_key_file.read_bytes(),
        algorithm="RS256",
        issuer=settings.issuer,
        audience=settings.audience,
    )
    app = create_app(
        Database(settings.database_url.get_secret_value),
        auth,
        docs=settings.docs,
        plugins=[
            settings.service(),
            Protection(
                hosts=settings.allowed_hosts,
                burst=settings.rate_burst,
                per_second=settings.rate_per_second,
                max_body=settings.max_body,
            ),
        ],
    )
    app.add_middleware(Telemetry)

    @app.get("/health/ready")
    async def ready(db: Inject[AsyncSession]) -> dict[str, str]:
        await db.execute(select(outbox.c.id).limit(1))
        return {"status": "ok"}
