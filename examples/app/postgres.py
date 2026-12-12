"""Run this module explicitly to create and seed the demo table, then serve app."""

import asyncio
import os
from dataclasses import asdict

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine

from mounted import App, Service
from mounted.sqlalchemy import Database

from .identity import Authentication
from .main import SEED
from .tasks.domain import TaskRepository
from .tasks.plugin import Tasks
from .tasks.sql import SQLTasks, metadata, tasks


def database_url() -> str:
    return os.environ["MOUNTED_DATABASE_URL"]


def create_app(database: Database, *, extra_plugins=()) -> App:
    return App(
        plugins=[
            Authentication(),
            database,
            Service(TaskRepository, SQLTasks, scope="call"),
            Tasks(),
            *extra_plugins,
        ]
    )


async def initialize(url: str):
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            statement = insert(tasks).values([asdict(task) for task in SEED])
            await conn.execute(statement.on_conflict_do_nothing(index_elements=[tasks.c.id]))
    finally:
        await engine.dispose()


app = create_app(Database(database_url, pool_pre_ping=True))


if __name__ == "__main__":
    asyncio.run(initialize(database_url()))
