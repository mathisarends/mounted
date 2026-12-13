"""In-process HTTP and WebSocket tests. Install mounted[test] for client dependencies."""

import inspect
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import copy
from typing import TYPE_CHECKING

from ..app import App
from ..declarations import Context, Plugin, Service, _Field
from ..graph import BuildError, members

if TYPE_CHECKING:
    import httpx2
    from starlette.testclient import TestClient


def _replacement(original, value):
    if isinstance(value, Service | Context):
        if original.key is not value.key or isinstance(original, Context) != isinstance(
            value, Context
        ):
            raise ValueError("An override must preserve the service or context key and kind")
        return value
    if isinstance(original, Context):
        raise ValueError("Override trusted context with an explicit context declaration")
    if inspect.isclass(value) or inspect.isroutine(value):
        return Service(original.key, value, scope=original.scope)
    if original.scope == "call":
        raise ValueError("Use a class or typed factory for a call-scoped override")

    def provide() -> object:
        return value

    return Service(original.key, provide)


def _isolated(app: App, overrides: Mapping[type, object]) -> App:
    """Replace declarations before validation, including inside nested features."""
    used = set()
    seen = {}

    def replace(item):
        if isinstance(item, Plugin):
            # Preserve cycles for the graph compiler's normal diagnostics.
            if id(item) in seen:
                return seen[id(item)]
            instance = copy(item)
            seen[id(item)] = instance
            instance.services = tuple(replace(child) for child in item.services)
            instance.plugins = tuple(replace(child) for child in item.plugins)
            return instance
        if isinstance(item, Service | Context) and item.key in overrides:
            used.add(item.key)
            return _replacement(item, overrides[item.key])
        return item

    local = App(
        plugins=[replace(item) for item in app._plugins], shutdown_timeout=app.shutdown_timeout
    )
    local._http = copy(app._http)
    local._functions = app._functions.copy()
    if unknown := overrides.keys() - used:
        key = next(iter(unknown))
        raise BuildError(
            "override",
            "Test",
            key,
            "Unknown service override",
            "Select a key declared by the application",
        )
    local.build()
    return local


class TestSession:
    """Usable with either a sync or async context manager, once per test."""

    def __init__(self, source: App, overrides, headers, base_url):
        self.app = _isolated(source, overrides)
        self._options = {"headers": dict(headers), "base_url": base_url}
        self._context = None

    def _enter(self, context):
        if self._context is not None:
            raise RuntimeError("Create a fresh app.test() context per test")
        self._context = context
        return context

    def __enter__(self) -> "TestClient":
        from starlette.testclient import TestClient

        return self._enter(
            TestClient(self.app, follow_redirects=False, **self._options)
        ).__enter__()

    def __exit__(self, *exc):
        return self._context.__exit__(*exc)

    @asynccontextmanager
    async def _client(self) -> AsyncIterator["httpx2.AsyncClient"]:
        import httpx2

        transport = httpx2.ASGITransport(app=self.app)
        async with (
            self.app.runtime,
            httpx2.AsyncClient(transport=transport, **self._options) as client,
        ):
            yield client

    async def __aenter__(self) -> "httpx2.AsyncClient":
        return await self._enter(self._client()).__aenter__()

    async def __aexit__(self, *exc):
        return await self._context.__aexit__(*exc)


def bind[T: Plugin](declaration: T, **fields: object) -> T:
    """Make an isolated handler for direct unit tests, without setup or lifecycle work."""
    required = {name for name, value in members(declaration).items() if isinstance(value, _Field)}
    if fields.keys() != required:
        raise TypeError("Supply exactly the plugin's needs() fields")
    instance = copy(declaration)
    instance._bindings = fields
    return instance
