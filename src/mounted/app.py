"""The ASGI composition root. The kernel knows nothing about protocols."""

from collections.abc import Callable, Iterable

from .declarations import Context, Plugin, Service
from .graph import BuildError, Plan, build
from .http import Error, Route
from .http.adapter import HTTP
from .runtime import Runtime


class App:
    def __init__(
        self, *, plugins: Iterable[Plugin | Service | Context] = (), shutdown_timeout: float = 10
    ):
        self._plugins = (HTTP(), *plugins)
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

    def get(self, path: str, *, name: str | None = None, raises: Iterable[Error] = ()):
        return self._declare(Route("GET", path, name, tuple(raises)))

    def post(self, path: str, *, name: str | None = None, raises: Iterable[Error] = ()):
        return self._declare(Route("POST", path, name, tuple(raises)))

    def build(self) -> Plan:
        if self._runtime is not None:
            return self._runtime.plan
        self._frozen = True
        plan = build(self._plugins, self._functions)
        runtime = Runtime(plan, timeout=self._timeout)
        transports = {}
        for node in plan.nodes:
            plugin = node.declaration
            if isinstance(plugin, Plugin) and plugin.protocol:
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
