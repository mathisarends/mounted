import asyncio
import os
from dataclasses import asdict
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from examples.app.main import SEED
from examples.app.postgres import create_app
from examples.app.tasks.domain import Status
from examples.app.tasks.sql import metadata, tasks
from mounted import App, Inject
from mounted.sqlalchemy import Database, SQLAlchemyUnitOfWork

ALICE = {"Authorization": "Bearer demo-alice"}
FIRST = f"/tasks/{SEED[0].id}"


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def database(request, tmp_path):
    options = {}
    if request.param == "postgres":
        url = os.environ.get("MOUNTED_TEST_DATABASE_URL")
        if not url:
            pytest.skip("Set MOUNTED_TEST_DATABASE_URL for PostgreSQL integration tests")
        # Work only in a unique schema created by this test.
        schema = "mounted_test_" + uuid4().hex
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(CreateSchema(schema))
        options = {"connect_args": {"server_settings": {"search_path": schema}}}
    else:
        url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/test.db"

    engine = create_async_engine(url, **options)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(insert(tasks), [asdict(task) for task in SEED])
        yield Database(url, **options), engine
    finally:
        await engine.dispose()
        if request.param == "postgres":
            async with admin.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True))
            await admin.dispose()


def test_database_is_lazy_and_credentials_stay_out_of_contracts():
    def offline():
        raise AssertionError("URL factory called before startup")

    app = create_app(Database(offline))
    assert "tasks.complete" in str(app.openapi())
    assert app.build() is app.build()


async def test_commit_is_visible_to_a_new_app_and_foreign_tasks_are_hidden(database):
    plugin, engine = database
    async with create_app(plugin).test(headers=ALICE) as client:
        for index in (1, 2):
            assert (await client.post(f"/tasks/{SEED[index].id}/completion")).status_code == (
                409 if index == 1 else 404
            )
        for _ in range(2):
            response = await client.post(FIRST + "/completion")
            assert response.json() == {"id": str(SEED[0].id), "status": "done"}
    async with create_app(plugin).test(headers=ALICE) as second:
        assert (await second.get(FIRST)).json()["status"] == "done"
    async with engine.connect() as conn:
        assert await conn.scalar(select(tasks.c.revision).where(tasks.c.id == SEED[0].id)) == 1


async def test_one_session_per_call_rolls_back_after_sql_execution_and_cancellation(database):
    plugin, engine = database
    app = App(plugins=[plugin])
    ready = asyncio.Event()
    sessions = []
    engines = []

    @app.post("/{mode}")
    async def write(
        mode: str,
        db: Inject[AsyncSession],
        unit: Inject[SQLAlchemyUnitOfWork],
        pool: Inject[AsyncEngine],
    ) -> int:
        assert db is unit.session
        sessions.append(db)
        engines.append(pool)
        await db.execute(update(tasks).values(status=Status.DONE))
        if mode == "cancel":
            ready.set()
            await asyncio.Event().wait()
        if mode == "error":
            raise RuntimeError("after SQL")
        return "invalid" if mode == "bad-result" else 1

    async with app.test() as client:
        for mode in ("error", "bad-result"):
            assert (await client.post("/" + mode)).status_code == 500
        task = asyncio.create_task(client.post("/cancel"))
        await asyncio.wait_for(ready.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with engine.connect() as conn:
            assert (
                list(await conn.scalars(select(tasks.c.id).where(tasks.c.status == Status.DONE)))
                == []
            )
        assert (await client.post("/ok")).json() == 1
        assert len(set(sessions)) == 4 and len(set(engines)) == 1
        assert all(not session.in_transaction() for session in sessions)
        assert engines[0].pool.checkedout() == 0


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_concurrent_retries_and_deferred_commit_failure(database):
    plugin, engine = database

    app = create_app(plugin)
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE delayed (id INTEGER UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        )

    reached = []

    @app.post("/deferred")
    async def deferred(session: Inject[AsyncSession]) -> str:
        await session.execute(text("INSERT INTO delayed VALUES (1), (1)"))
        reached.append(True)
        return "would have sent success"

    async with app.test(headers=ALICE) as client, asyncio.timeout(15):
        response = await client.post("/deferred")
        assert reached and response.status_code == 500
        assert response.json()["code"] == "internal_error" and "delayed" not in response.text
        results = await asyncio.gather(*(client.post(FIRST + "/completion") for _ in range(5)))
        assert all(r.status_code == 200 and r.json()["status"] == "done" for r in results)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM delayed")) == 0
        assert await conn.scalar(select(tasks.c.revision).where(tasks.c.id == SEED[0].id)) == 1
