"""The small ownership contract shared with Harnessed's kernel.Scope."""

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any, Protocol, Self

type Disposer = Callable[[], Awaitable[None]]


class Owner(Protocol):
    def fork(self) -> Self: ...
    def __getitem__[T](self, key: type[T]) -> T: ...
    def provide(self, key: type, value: Any) -> Disposer: ...
    def effect(self, cleanup: Callable) -> Disposer: ...
    async def aclose(self) -> None: ...


async def resolve(value):
    return await value if inspect.isawaitable(value) else value


async def finish(work):
    """Let teardown finish even if its caller is cancelled again."""
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


class LocalOwner:
    """Single-binding subset sufficient for a prevalidated, static plan."""

    def __init__(self, parent=None):
        self._parent = parent
        self._values = {}
        self._stack = AsyncExitStack()
        self._closed = False

    def _check(self):
        if self._closed:
            raise RuntimeError("Scope is closed")

    def fork(self) -> Self:
        self._check()
        return type(self)(self)

    def __getitem__[T](self, key: type[T]) -> T:
        if key not in self._values and self._parent is not None:
            return self._parent[key]
        return self._values[key]

    def provide(self, key: type, value: Any) -> Disposer:
        self._check()
        if key in self._values:
            raise RuntimeError("Duplicate local binding")
        self._values[key] = value

        def remove():
            del self._values[key]

        return self.effect(remove)

    def effect(self, cleanup: Callable) -> Disposer:
        self._check()
        pending = True

        async def dispose():
            nonlocal pending
            if pending:
                pending = False
                await resolve(cleanup())

        self._stack.push_async_callback(dispose)
        return dispose

    async def aclose(self) -> None:
        self._closed = True
        await self._stack.aclose()
