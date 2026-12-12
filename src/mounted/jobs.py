"""Durable, at-least-once jobs using the caller's SQLAlchemy transaction."""

import asyncio
import logging
import math
from dataclasses import dataclass
from time import time
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import TypeAdapter
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from . import Context, Plugin, Scope, Service, Unavailable, needs, registration

log = logging.getLogger("mounted.jobs")
outbox = Table(
    "mounted_outbox",
    MetaData(),
    Column("id", Uuid, primary_key=True),
    Column("name", String(200), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("due", Float, nullable=False, index=True),
    Column("attempts", Integer, nullable=False, default=0),
    Column("lease", Uuid),
    Column("failed", Boolean, nullable=False, default=False),
)


@dataclass(frozen=True)
class Job:
    name: str
    attempts: int
    retry_delay: float
    every: float | None


def job(name: str, *, attempts: int = 3, retry_delay: float = 1, every: float | None = None):
    if (
        not name
        or len(name) > 200
        or not 1 <= attempts <= 32
        or not math.isfinite(retry_delay)
        or retry_delay < 0
    ):
        raise ValueError("Invalid job name or retry limits")
    if every is not None and (not math.isfinite(every) or every <= 0):
        raise ValueError("Invalid schedule")
    return registration(Job(name, attempts, retry_delay, every))


class Outbox:
    def __init__(self, session: AsyncSession, worker: "Worker"):
        self.session = session
        self.worker = worker

    async def enqueue(self, name: str, *, delay: float = 0, **payload) -> UUID:
        if not math.isfinite(delay) or delay < 0:
            raise ValueError("Invalid delay")
        if name not in self.worker.handlers:
            raise ValueError("Unknown job")
        values = self.worker.arguments(name, payload)
        encoded = {
            key: self.worker.codecs[name][key].dump_python(value, mode="json")
            for key, value in values.items()
        }
        key = uuid4()
        await self.session.execute(
            outbox.insert().values(id=key, name=name, payload=encoded, due=time() + delay)
        )
        return key


class Worker:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    def setup(self, scope: Scope):
        self.runtime = scope.runtime
        self.handlers = {h.name: h for h in self.runtime.plan.handlers_for(Job)}
        self.codecs = {
            h.name: {p.name: TypeAdapter(p.annotation) for p in h.signature.parameters.values()}
            for h in self.handlers.values()
        }

    def arguments(self, name, payload):
        self.handlers[name].signature.bind(**payload)
        return {
            key: self.codecs[name][key].validate_python(value, extra="forbid")
            for key, value in payload.items()
        }

    async def schedule(self):
        for name, handler in self.handlers.items():
            if interval := handler.recipe.every:
                key = uuid5(NAMESPACE_URL, f"mounted:periodic:{name}")
                try:
                    async with self.engine.begin() as conn:
                        if await conn.scalar(select(outbox.c.id).where(outbox.c.id == key)) is None:
                            await conn.execute(
                                outbox.insert().values(
                                    id=key, name=name, payload={}, due=time() + interval
                                )
                            )
                except IntegrityError:
                    # A second worker may have installed the same recurring job.
                    async with self.engine.connect() as conn:
                        if await conn.scalar(select(outbox.c.id).where(outbox.c.id == key)) is None:
                            raise

    async def run_once(self) -> bool:
        now = time()
        lease = uuid4()
        due = (outbox.c.due <= now) & ~outbox.c.failed & outbox.c.name.in_(self.handlers)
        candidate = (
            select(outbox.c.id)
            .where(due)
            .order_by(outbox.c.due, outbox.c.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        async with self.engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(outbox)
                        .where(outbox.c.id == candidate, due)
                        .values(lease=lease, due=now + 60)
                        .returning(*outbox.c)
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return False
        handler = self.handlers[row.name]
        current = (outbox.c.id == row.id) & (outbox.c.lease == lease)
        try:
            async with asyncio.timeout(45), self.runtime.call(handler) as call:
                await call.invoke(self.arguments(row.name, row.payload))
        except Unavailable:
            raise
        except Exception:
            count = row.attempts + 1
            terminal = count >= handler.recipe.attempts
            log.warning("Job %s attempt %d failed", row.name, count)
            change = (
                update(outbox)
                .where(current)
                .values(
                    failed=terminal,
                    attempts=count,
                    lease=None,
                    due=time() + min(3600, handler.recipe.retry_delay * 2 ** (count - 1)),
                )
            )
        else:
            if handler.recipe.every and row.id == uuid5(
                NAMESPACE_URL, f"mounted:periodic:{row.name}"
            ):
                change = (
                    update(outbox)
                    .where(current)
                    .values(due=time() + handler.recipe.every, attempts=0, lease=None)
                )
            else:
                change = outbox.delete().where(current)
        async with self.engine.begin() as conn:
            await conn.execute(change)
        return True

    async def run(self, interval):
        while True:
            try:
                if not await self.run_once():
                    await asyncio.sleep(interval)
            except Unavailable:
                return
            except Exception:
                log.error("Job store unavailable. Check the outbox migration and connection.")
                await asyncio.sleep(max(1, interval))


class Jobs(Plugin):
    accepts = Job
    services = (Service(Worker), Service(Outbox, scope="call"))
    worker = needs(Worker)

    def __init__(self, *, poll_interval: float = 1, enabled: bool = True):
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Invalid polling interval")
        self.interval = poll_interval
        self.enabled = enabled

    def validate_plan(self, plan):
        for handler in plan.handlers_for(Job):
            if any(isinstance(n.declaration, Context) for n in plan.dependencies(handler)):
                raise handler.error(
                    "job.context", "Job retains caller identity", "Pass explicit job data"
                )
            if handler.recipe.every and handler.signature.parameters:
                raise handler.error(
                    "job.periodic", "Scheduled job has inputs", "Use an argument-free job"
                )

    async def setup(self, scope: Scope):
        if self.enabled:
            await self.worker.schedule()
            scope.worker(lambda: self.worker.run(self.interval))
