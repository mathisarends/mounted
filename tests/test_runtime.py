import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from mounted import (
    CallFinished,
    Context,
    Inject,
    Plugin,
    Runtime,
    Service,
    Started,
    Stopping,
    Unavailable,
    build,
    hook,
    needs,
    registration,
)
from mounted.ownership import LocalOwner


def owners():
    yield LocalOwner
    if root := os.getenv("HARNESSED_SOURCE"):
        # Import the unmodified kernel as a standalone package, skipping the SDK __init__.
        sys.path.insert(0, str(Path(root).resolve() / "harnessed"))
        try:
            from kernel import Scope
        finally:
            sys.path.pop(0)
        assert "harnessed" not in sys.modules
        yield Scope


@pytest.fixture(params=list(owners()))
def owner(request):
    return request.param


@dataclass(frozen=True)
class Command:
    name: str


class Commands(Plugin):
    accepts = Command


async def test_failed_setup_unwinds_even_partial_and_broken_cleanup(owner):
    log = []

    class First:
        def setup(self, scope):
            log.append("first")
            scope.effect(lambda: log.append("close first"))

    class Last(Plugin):
        first = needs(First)

        async def setup(self, scope):
            log.append("last")
            dispose = scope.effect(lambda: log.append("early"))
            await dispose()
            scope.effect(lambda: log.append("close last"))
            scope.effect(lambda: 1 / 0)
            raise RuntimeError("fail start")

    plan = build([Last(), Service(First)])
    runtime = Runtime(plan, owner_factory=owner)
    with pytest.raises(RuntimeError, match="fail start"):
        await runtime.start()
    await runtime.stop()
    assert log == ["first", "last", "early", "close last", "close first"]


class Pool:
    def __init__(self):
        self.events = []


async def make_pool() -> Pool:
    return Pool()


class Unit:
    def __init__(self, pool: Pool, actor: str):
        self.pool = pool
        self.actor = actor

    def setup(self, scope):
        scope.participate(self)
        scope.effect(lambda: self.pool.events.append("released"))

    async def commit(self):
        if self.actor == "broken":
            raise ValueError("commit")
        self.pool.events.append("commit")

    async def rollback(self):
        self.pool.events.append("rollback")


class HandlerPlugin(Plugin, scope="call"):
    unit = needs(Unit)

    @registration(Command("read"))
    async def read(self, number: int, actor: Inject[str]):
        self.actor = actor
        await asyncio.sleep(0)
        assert self.actor == self.unit.actor
        return self, self.unit, number


def declarations():
    return [
        Commands(),
        HandlerPlugin(),
        Service(Unit, scope="call"),
        Context(str),
        Service(Pool, make_pool),
    ]


async def test_concurrent_calls_do_not_share_activations_or_transactions(owner):
    shared = declarations()
    first, second = [Runtime(build(shared), owner_factory=owner) for _ in range(2)]

    async def invoke(runtime, token):
        async with runtime.call(runtime.plan.handlers[0]) as call:
            return await call.invoke({"number": 2}, context={str: token})

    async with second:
        async with first:
            a, b, c = await asyncio.gather(
                invoke(first, "a"), invoke(first, "b"), invoke(second, "c")
            )
            assert a[0] is not b[0] and a[1] is not b[1]
            assert a[1].pool is b[1].pool and a[1].pool is not c[1].pool
            assert a[1].pool.events.count("commit") == 2
            with pytest.raises(RuntimeError):
                _ = a[0].unit
        assert (await invoke(second, "d"))[1].pool is c[1].pool

    with pytest.raises(Unavailable):
        await invoke(first, "e")


async def test_commit_boundary_and_observer_failure(owner, caplog):
    events = []

    class Observer(Plugin):
        @hook(Started)
        def ready(self, event):
            events.append("start")

        @hook(CallFinished)
        def done(self, event):
            events.append(event.succeeded)
            raise RuntimeError("observer failure")

        @hook(Stopping)
        def stop(self, event):
            events.append("stop")

    plan = build([*declarations(), Observer()])
    async with Runtime(plan, owner_factory=owner) as runtime:
        handler = plan.handlers[0]
        with pytest.raises(ValueError, match="render"):
            async with runtime.call(handler) as call:
                _, unit, _ = await call.invoke({"number": 1}, context={str: "a"})
                raise ValueError("render")
        with pytest.raises(ValueError, match="commit"):
            async with runtime.call(handler) as call:
                await call.invoke({"number": 1}, context={str: "broken"})
        async with runtime.call(handler) as call:
            await call.invoke({"number": 1}, context={str: "a"})
        assert unit.pool.events == [
            "rollback",
            "released",
            "rollback",
            "released",
            "commit",
            "released",
        ]
    assert events == ["start", False, False, True, "stop"]
    assert "observer failed" in caplog.text


async def test_shutdown_cancels_and_drains_call_before_pool(owner):
    log = []
    ready = asyncio.Event()

    class Listener(Plugin):
        def setup(self, scope):
            scope.effect(lambda: log.append("pool"))

    plan = build([*declarations(), Listener()])
    runtime = Runtime(plan, timeout=0, owner_factory=owner)

    async def work():
        async with runtime.call(plan.handlers[0]) as call:
            await call.invoke({"number": 1}, context={str: "name"})
            call.effect(lambda: log.append("call"))
            ready.set()
            await asyncio.Event().wait()

    await runtime.start()
    task = asyncio.create_task(work())
    await ready.wait()
    await asyncio.gather(runtime.stop(), runtime.stop())
    assert task.cancelled()
    assert log == ["call", "pool"]


async def test_connection_shutdown_preserves_child_order_and_observer_order(owner):
    events = []
    ready = asyncio.Event()

    class First(Plugin):
        pool = needs(Pool)

        @hook(Started)
        def start(self, event):
            events.append("first")

    class Second(Plugin):
        def setup(self, scope):
            scope.effect(lambda: events.append("root"))

        @hook(Started)
        def start(self, event):
            events.append("second")

    plan = build([First(), Second(), *declarations()])
    runtime = Runtime(plan, owner_factory=owner, timeout=0)

    async def session():
        async with runtime.connection() as connection:
            connection.effect(lambda: events.append("connection"))
            async with connection.call(plan.handlers[0]) as call:
                await call.invoke({"number": 1}, context={str: "user"})
                call.effect(lambda: events.append("call"))
                ready.set()
                await asyncio.Event().wait()

    await runtime.start()
    task = asyncio.create_task(session())
    await asyncio.wait_for(ready.wait(), timeout=2)
    await runtime.stop()
    assert task.cancelled()
    assert events == ["first", "second", "call", "connection", "root"]
