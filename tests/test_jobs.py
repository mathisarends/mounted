import asyncio
from time import time

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from mounted import App, BuildError, Inject, Plugin
from mounted.jobs import Jobs, Outbox, Worker, job, outbox
from mounted.sqlalchemy import Database


async def test_transaction_retry_restart_and_failure(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/jobs.db"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(outbox.metadata.create_all)
    attempts = []

    class Work(Plugin):
        @job("work", attempts=2, retry_delay=0)
        async def work(self, value: int, db: Inject[AsyncSession]):
            attempts.append(db)
            if value == 0 or len(attempts) == 1:
                raise RuntimeError

    app = App(plugins=[Database(url), Jobs(enabled=False), Work()])

    @app.post("/{value}")
    async def enqueue(value: int, queue: Inject[Outbox]) -> int:
        await queue.enqueue("work", value=value, delay=60)
        return "invalid" if value < 0 else value

    async with app.test() as client:
        assert (await client.post("/-1")).status_code == 500
        assert (await client.post("/1")).status_code == 200
        assert (await client.post("/0")).status_code == 200

    async with app.runtime:
        async with app.runtime.connection() as conn:
            worker = conn[Worker]
        assert not await worker.run_once()
        async with engine.begin() as sql:
            rows = (await sql.execute(select(outbox))).all()
            assert len(rows) == 2
            for row in rows:
                await sql.execute(
                    update(outbox)
                    .where(outbox.c.id == row.id)
                    .values(due=time() - 1 if row.payload["value"] else time() + 10)
                )
        assert await worker.run_once()
        assert await worker.run_once()
        assert not await worker.run_once()
        async with engine.begin() as sql:
            await sql.execute(update(outbox).values(due=0))
        assert await worker.run_once()
        assert await worker.run_once()
        assert not await worker.run_once()
        async with engine.connect() as sql:
            failed = (await sql.execute(select(outbox))).one()
            assert failed.failed and failed.attempts == 2
        assert len(set(attempts)) == 4
    await engine.dispose()


async def test_periodic_job_stops_with_its_app(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/periodic.db"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(outbox.metadata.create_all)
    await engine.dispose()
    ticks = asyncio.Queue()

    class Timer(Plugin):
        @job("tick", every=0.02)
        async def tick(self):
            ticks.put_nowait(1)

    app = App(plugins=[Database(url), Jobs(poll_interval=0.01), Timer()])
    async with app.runtime, asyncio.timeout(5):
        await ticks.get()
        await ticks.get()
    remaining = ticks.qsize()
    await asyncio.sleep(0.05)
    assert remaining == ticks.qsize()


def test_periodic_input_rejected():
    class Timer(Plugin):
        @job("bad", every=1)
        def periodic(self, value: str):
            pass

    with pytest.raises(BuildError, match="Scheduled job"):
        App(plugins=[Database("bad"), Jobs(), Timer()]).build()
