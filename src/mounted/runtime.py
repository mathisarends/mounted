"""Scope activation, invocation and shutdown. Transports own all wire formats."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

from .declarations import Context, Plugin
from .graph import Handler, Node, Plan, members
from .ownership import Disposer, LocalOwner, Owner, finish, resolve

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Started:
    pass


@dataclass(frozen=True)
class Stopping:
    pass


@dataclass(frozen=True)
class CallFinished:
    name: str
    succeeded: bool


def hook[F: Callable](event: type) -> Callable[[F], F]:
    def declare(function: F) -> F:
        vars(function)["__mounted_event__"] = event
        return function

    return declare


class UnitOfWork(Protocol):
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...


class Unavailable(RuntimeError):
    pass


class Scope:
    def __init__(self, runtime: "Runtime", owner: Owner):
        self.runtime = runtime
        self._owner = owner
        self._plugins: dict[Node, Plugin] = {}
        self._observers: list[tuple[type, Callable]] = []
        self._workers: list[Callable] = []

    def worker(self, run: Callable):
        """Register a coroutine factory during app setup, before accepting calls."""
        if isinstance(self, (Call, Connection)) or self.runtime._running:
            raise RuntimeError("Workers must be registered during application setup")
        self._workers.append(run)

    def __getitem__[T](self, key: type[T]) -> T:
        return self._owner[key]

    def effect(self, cleanup: Callable) -> Disposer:
        """Register immediately after acquisition. Early disposal is idempotent."""
        return self._owner.effect(cleanup)

    async def _activate(self, node: Node):
        dependencies = {name: self[key] for name, key in node.inputs}
        if isinstance(node.declaration, Plugin):
            instance = deepcopy(node.declaration)
            instance._bindings = dependencies
            self._plugins[node] = instance
            self.effect(lambda: setattr(instance, "_bindings", None))
        else:
            instance = await resolve(node.factory(**dependencies))
            self._owner.provide(node.declaration.key, instance)
        if setup := getattr(instance, "setup", None):
            await resolve(setup(self))

    def _observe(self, node: Node):
        instance = self._plugins[node]
        for fn in members(instance).values():
            event = getattr(fn, "__mounted_event__", None)
            if event is not None:
                self._observers.append((event, fn.__get__(instance)))

    async def _notify(self, event):
        for kind, observer in self._observers:
            if isinstance(event, kind):
                try:
                    await resolve(observer(event))
                except Exception:
                    logger.exception("Mounted observer failed")

    async def _close(self):
        try:
            await self._owner.aclose()
        except Exception:
            logger.exception("Mounted scope cleanup failed")
        finally:
            self._plugins.clear()
            self._observers.clear()


class Connection(Scope):
    """A transport-owned scope for a sequence of independent invocations."""

    def __init__(self, runtime, root):
        super().__init__(runtime, root._owner.fork())
        self._root = root
        self._task = asyncio.current_task()
        self._busy = False

    @asynccontextmanager
    async def call(self, handler: Handler):
        if self._task is not asyncio.current_task() or self._busy:
            raise RuntimeError("Run one call at a time in the connection's owning task")
        self._busy = True
        try:
            async with self.runtime._invoke(handler, self, self._root) as call:
                yield call
        finally:
            self._busy = False


class Call(Scope):
    def __init__(self, runtime, parent: Scope, root: Scope, handler: Handler):
        super().__init__(runtime, parent._owner.fork())
        self._root = root
        self._handler = handler
        self._invoked = False
        self._unit: UnitOfWork | None = None
        self._committed: list[Callable] = []

    @property
    def handler(self) -> Handler:
        return self._handler

    def after_commit(self, callback: Callable):
        """Best-effort notification after a successful call, before resources close."""
        self._committed.append(callback)

    def participate(self, unit: UnitOfWork):
        """One atomic commit boundary per call."""
        if self._unit is not None and self._unit is not unit:
            raise RuntimeError("Only one unit of work may participate in a call")
        self._unit = unit

    async def invoke(
        self, arguments: Mapping[str, Any], *, context: Mapping[type, Any] | None = None
    ):
        if self._invoked:
            raise RuntimeError("Open a new scope for each invocation")
        self._invoked = True
        handler = self._handler
        handler.signature.bind(**arguments)
        required = self.runtime.requirements[handler]
        expected = {n.declaration.key for n in required if isinstance(n.declaration, Context)}
        context = context or {}
        if set(context) != expected:
            raise ValueError("Trusted context does not match the handler declaration")
        for key, value in context.items():
            self._owner.provide(key, value)
        for node in required:
            if node.scope == "call" and not isinstance(node.declaration, Context):
                await self._activate(node)
        function = handler.function
        if plugin := handler.plugin:
            if plugin.scope == "call":
                await self._activate(plugin)
                self._observe(plugin)
                instance = self._plugins[plugin]
            else:
                instance = self._root._plugins[plugin]
            function = function.__get__(instance)
        injected = {name: self[key] for name, key in handler.injected}
        return await resolve(function(**arguments, **injected))

    async def _release(self, succeeded):
        if succeeded:
            for callback in self._committed:
                try:
                    await resolve(callback())
                except Exception:
                    logger.exception("Post-commit observer failed")
        if not succeeded and self._unit is not None:
            try:
                await self._unit.rollback()
            except Exception:
                logger.exception("Mounted rollback failed")
        event = CallFinished(self._handler.name, succeeded)
        try:
            await self._root._notify(event)
            await self._notify(event)
        finally:
            await self._close()


class Runtime:
    def __init__(
        self, plan: Plan, *, timeout: float = 10, owner_factory: Callable[[], Owner] = LocalOwner
    ):
        self.plan = plan
        self.requirements = {handler: plan.dependencies(handler) for handler in plan.handlers}
        self._owner_factory = owner_factory
        self._timeout = timeout
        self._root: Scope | None = None
        self._active: dict[asyncio.Task, asyncio.Future] = {}
        self._running = False
        self._workers = []
        self._lifecycle = asyncio.Lock()

    async def start(self):
        async with self._lifecycle:
            if self._running:
                raise RuntimeError("Runtime already started")
            root = Scope(self, self._owner_factory())
            try:
                for node in self.plan.nodes:
                    if node.scope == "app":
                        await root._activate(node)
                for plugin in self.plan.plugins:
                    if plugin.scope == "app":
                        root._observe(plugin)
                await root._notify(Started())
            except BaseException:
                await finish(root._close())
                raise
            self._root = root
            self._running = True
            self._workers = [asyncio.create_task(run()) for run in root._workers]

    @contextmanager
    def _work(self):
        if not self._running or self._root is None:
            raise Unavailable("Application is not accepting calls")
        task = asyncio.current_task()
        if task in self._active:
            raise RuntimeError("Nested invocations need independent tasks")
        self._active[task] = asyncio.get_running_loop().create_future()
        try:
            yield self._root
        finally:
            self._active.pop(task).set_result(None)

    @asynccontextmanager
    async def connection(self):
        with self._work() as root:
            connection = Connection(self, root)
            try:
                yield connection
            finally:
                connection._task = None
                await finish(connection._close())

    @asynccontextmanager
    async def call(self, handler: Handler):
        """Validate and serialize inside this block. Only send after it exits."""
        with self._work() as root:
            async with self._invoke(handler, root, root) as call:
                yield call

    @asynccontextmanager
    async def _invoke(self, handler: Handler, parent: Scope, root: Scope):
        if not self._running:
            raise Unavailable("Application is not accepting calls")
        if handler not in self.requirements:
            raise ValueError("Handler belongs to a different plan")
        call = Call(self, parent, root, handler)
        succeeded = False
        try:
            yield call
            if call._unit is not None:
                await call._unit.commit()
            succeeded = True
        finally:
            await finish(call._release(succeeded))

    async def stop(self):
        async with self._lifecycle:
            if not self._running:
                return
            self._running = False
            await finish(self._drain())
            self._root = None

    async def _drain(self):
        if self._active:
            _, pending = await asyncio.wait(self._active.values(), timeout=self._timeout)
            for task, done in self._active.items():
                if done in pending:
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        try:
            await self._root._notify(Stopping())
        finally:
            await self._root._close()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.stop()
