"""The ASGI composition root. The kernel knows nothing about protocols."""

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING

from starlette.routing import compile_path

from .declarations import Context, Plugin, Service
from .graph import BuildError, Plan, build
from .http import Middleware, Route, Routes, middleware
from .http.adapter import HTTP
from .http.contract import TEMPLATE
from .runtime import Runtime

if TYPE_CHECKING:
    from .testing import TestSession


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
        self._sockets = ()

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
                key = plugin.protocol
                if key == "websocket":
                    path = getattr(plugin, "path", "")
                    if not path.startswith("/") or "{" in path:
                        raise BuildError(
                            "transport",
                            node.owner,
                            type(plugin),
                            "Invalid WebSocket endpoint",
                            "Use a fixed absolute path",
                        )
                    key = (key, path)
                if key in transports or node.scope != "app":
                    raise BuildError(
                        "transport",
                        node.owner,
                        type(plugin),
                        "Invalid ASGI protocol registration",
                        "Install one application plugin per protocol and WebSocket path",
                    )
                transports[key] = plugin.transport(runtime)
        sockets = self._socket_routes(plan, runtime, transports)
        dispatch = self._dispatch
        for node in reversed(plan.plugins):
            if wrap := getattr(node.declaration, "wrap_asgi", None):
                if node.scope != "app":
                    raise BuildError(
                        "transport",
                        node.owner,
                        type(node.declaration),
                        "ASGI wrapper requires app scope",
                        "Declare an app-scoped plugin",
                    )
                dispatch = wrap(dispatch)
        self._serve = dispatch
        self._transports = transports
        self._sockets = sockets
        self._runtime = runtime
        return plan

    def _socket_routes(self, plan: Plan, runtime: Runtime, transports: dict) -> tuple:
        """Collect path templates. Fixed paths win over templates, then declaration order."""
        paths = {key[1] for key in transports if isinstance(key, tuple)}
        routes = []
        for node in plan.plugins:
            collect = getattr(node.declaration, "websocket_routes", None)
            for path, endpoint in (collect(runtime) if collect else {}).items():
                key = TEMPLATE.sub("{}", path)
                if key in paths:
                    raise BuildError(
                        "route",
                        node.owner,
                        type(node.declaration),
                        f"Conflicting WebSocket {path}",
                        "Use a distinct path",
                    )
                paths.add(key)
                routes.append((path, compile_path(path)[0], endpoint))
        return tuple(sorted(routes, key=lambda route: "{" in route[0]))

    @property
    def runtime(self) -> Runtime:
        self.build()
        return self._runtime

    def transport(self, protocol: str, *, path: str | None = None):
        self.build()
        if protocol == "websocket":
            if path is not None:
                return self._transports[protocol, path]
            sockets = [
                v for k, v in self._transports.items() if isinstance(k, tuple) and k[0] == protocol
            ]
            if len(sockets) == 1:
                return sockets[0]
            raise KeyError("Select a WebSocket endpoint by path")
        return self._transports[protocol]

    def openapi(self) -> dict:
        return self.transport("http").openapi()

    def openrpc(self, *, path: str | None = None) -> dict:
        from .rpc.contract import document

        return document(self.transport("websocket", path=path), self.openapi()["info"])

    def test(
        self,
        *,
        overrides: Mapping[type, object] | None = None,
        headers: Mapping[str, str] | None = None,
        base_url: str = "http://testserver",
    ) -> "TestSession":
        """Create an independent client context with its own app lifespan."""
        from .testing import TestSession

        return TestSession(self, overrides or {}, headers or {}, base_url)

    async def __call__(self, scope, receive, send):
        protocol = scope["type"]
        if protocol == "lifespan":
            await self._lifespan(receive, send)
            return
        self.build()
        await self._serve(scope, receive, send)

    async def _dispatch(self, scope, receive, send):
        protocol = scope["type"]
        if protocol == "websocket":
            protocol = (protocol, scope["path"])
            if protocol not in self._transports:
                for _, pattern, endpoint in self._sockets:
                    if match := pattern.match(scope["path"]):
                        scope["path_params"] = match.groupdict()
                        await endpoint(scope, receive, send)
                        return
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
