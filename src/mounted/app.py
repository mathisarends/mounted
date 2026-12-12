"""The ASGI composition root. The kernel knows nothing about protocols."""

from collections.abc import Callable, Iterable

from .declarations import Context, Plugin, Service
from .graph import BuildError, Plan, build
from .http import Middleware, Route, Routes, middleware
from .http.adapter import HTTP
from .runtime import Runtime


class App(Routes):
    def __init__(
        self,
        *,
        plugins: Iterable[Plugin | Service | Context] = (),
        shutdown_timeout: float = 10,
        title: str = "Mounted",
        version: str = "0.1.0",
        docs: bool = True,
        middleware: Iterable[Middleware] = (),
    ):
        self._plugins = tuple(plugins)
        self._http = HTTP(title, version, docs, tuple(middleware))
        self._timeout = shutdown_timeout
        self._functions = []
        self._frozen = False
        self._runtime: Runtime | None = None
        self._transports = {}

    def _declare[F: Callable](self, route: Route) -> Callable[[F], F]:
        def declare(function: F) -> F:
            if self._frozen:
                raise BuildError(
                    "frozen",
                    f"App.{function.__name__}",
                    function,
                    "Application already built",
                    "Register routes before build or startup",
                )
            self._functions.append((route, function))
            return function

        return declare

    def add_middleware(self, factory: Callable, **options):
        if self._frozen:
            raise BuildError(
                "frozen",
                "App",
                factory,
                "Application already built",
                "Register middleware before build or startup",
            )
        self._http.middleware += (middleware(factory, **options),)

    def build(self) -> Plan:
        if self._runtime is not None:
            return self._runtime.plan
        self._frozen = True
        plan = build((self._http, *self._plugins), self._functions)
        runtime = Runtime(plan, timeout=self._timeout)
        transports = {}
        for node in plan.plugins:
            plugin = node.declaration
            if plugin.protocol:
                if plugin.protocol in transports or node.scope != "app":
                    raise BuildError(
                        "transport",
                        node.owner,
                        type(plugin),
                        "Invalid ASGI protocol registration",
                        "Install one application plugin for each protocol",
                    )
                transports[plugin.protocol] = plugin.transport(runtime)
        self._transports = transports
        self._runtime = runtime
        return plan

    @property
    def runtime(self) -> Runtime:
        self.build()
        return self._runtime

    def transport(self, protocol: str):
        self.build()
        return self._transports[protocol]

    def openapi(self) -> dict:
        return self.transport("http").openapi()

    async def __call__(self, scope, receive, send):
        protocol = scope["type"]
        if protocol == "lifespan":
            await self._lifespan(receive, send)
            return
        self.build()
        if protocol == "websocket" and protocol not in self._transports:
            await send({"type": "websocket.close", "code": 1008})
            return
        await self._transports[protocol](scope, receive, send)

    async def _lifespan(self, receive, send):
        await receive()
        try:
            await self.runtime.start()
        except BaseException:
            await send({"type": "lifespan.startup.failed", "message": "Mounted startup failed"})
            raise
        try:
            await send({"type": "lifespan.startup.complete"})
            await receive()
        finally:
            await self.runtime.stop()
        await send({"type": "lifespan.shutdown.complete"})
