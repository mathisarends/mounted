"""Optional raw WebSocket endpoints. The handler owns the messages, Mounted the handshake."""

import asyncio
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urlsplit

from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from . import BuildError, Context, Handler, Plugin, Runtime, Unavailable, http
from .auth import Access, Policy
from .http.adapter import Rejected, authorize, identity, problem, public_errors, scalars
from .http.contract import FORBIDDEN, INTERNAL, INVALID, Errors, authentication, compile_inputs

logger = logging.getLogger("mounted.ws")

FORBIDDEN_ORIGIN = http.Error(None, 403, "forbidden_origin")
UNAVAILABLE = http.Error(None, 503, "unavailable")


@dataclass(frozen=True)
class Socket:
    path: str
    name: str | None = None
    raises: tuple[http.Error, ...] = ()
    tags: tuple[str, ...] = ()
    access: Access = Access()
    strict_query: bool = True
    stream: ClassVar[bool] = True

    @property
    def needs(self):
        return (WebSocket, *self.access.needs)


def route(
    path: str,
    *,
    group: http.Routes | None = None,
    name: str | None = None,
    raises: Iterable[http.Error] = (),
    permissions: Iterable[str] = (),
    policies: Iterable[Policy] = (),
    strict_query: bool = True,
):
    """Publish a handler that accepts and serves an injected Starlette WebSocket.

    Pass an http.group or the App itself as group to register a function there.
    """
    access = Access.from_options(permissions, policies)
    recipe = Socket(path, name, tuple(raises), access=access, strict_query=strict_query)
    return (group or http.Routes())._declare(recipe)


class _Expired(Exception):
    pass


class _Endpoint:
    def __init__(self, plugin: "WebSockets", runtime: Runtime, handler: Handler, errors: Errors):
        self.plugin = plugin
        self.runtime = runtime
        self.handler = handler
        self.auth = authentication(runtime, handler, WebSocket)
        handler.recipe.access.validate(handler, self.auth.key if self.auth else None)
        if handler.signature.return_annotation not in (None, type(None)):
            raise handler.error("ws.result", "Unexpected result", "Annotate the result as None")
        try:
            self.inputs = compile_inputs(handler, handler.recipe.path)
        except BuildError:
            raise
        except (TypeError, ValueError) as exc:
            raise handler.error(
                "schema", "Invalid boundary type", "Use JSON-compatible annotations"
            ) from exc
        if any(item.source in ("body", "file") for item in self.inputs):
            raise handler.error(
                "ws.input", "A handshake has no body", "Receive messages from the WebSocket"
            )
        errors.check(
            handler,
            (
                *((self.auth.error,) if self.auth else ()),
                *handler.recipe.raises,
                FORBIDDEN,
                FORBIDDEN_ORIGIN,
                INVALID,
                INTERNAL,
                UNAVAILABLE,
            ),
        )

    async def __call__(self, scope, receive, send):
        socket = WebSocket(scope, receive, send)
        try:
            async with self.runtime.call(self.handler) as call:
                if not self.plugin.trusts(socket):
                    raise Rejected(FORBIDDEN_ORIGIN)
                context = await identity(socket, self.auth)
                values = scalars(socket, self.inputs, strict_query=self.handler.recipe.strict_query)
                await authorize(self.handler, context, values)
                await self._serve(call, socket, values, context)
        except WebSocketDisconnect:
            return
        except Rejected as exc:
            await self._refuse(socket, exc.error)
        except _Expired:
            await self._close(socket, 4401, "credentials_expired")
        except Unavailable:
            await self._refuse(socket, UNAVAILABLE, code=1012)
        except Exception:
            logger.exception("WebSocket %s failed", self.handler.name)
            await self._refuse(socket, INTERNAL)
        else:
            await self._close(socket, 1000)

    async def _serve(self, call, socket, values, context):
        """Run the handler until it returns or its caller's credentials stop being valid."""
        watch = None
        try:
            async with asyncio.timeout(None) as validity:
                if self.auth:
                    watch = asyncio.create_task(self._watch(socket, context, validity))
                with public_errors(self.handler):
                    await call.invoke(values, context={**context, WebSocket: socket})
        except TimeoutError:
            if validity.expired():
                raise _Expired from None
            raise
        finally:
            if watch:
                watch.cancel()

    async def _watch(self, socket, original, validity: asyncio.Timeout):
        try:
            while True:
                await asyncio.sleep(self.plugin.recheck)
                if await identity(socket, self.auth) != original:
                    break
        except Rejected:
            pass
        except Exception:
            logger.exception("WebSocket %s lost its verifier", self.handler.name)
        validity.reschedule(asyncio.get_running_loop().time())

    async def _refuse(self, socket: WebSocket, error: http.Error, code: int | None = None):
        """Answer a pending handshake with a problem document, otherwise close the socket."""
        if (
            socket.application_state is WebSocketState.CONNECTING
            and "websocket.http.response" in socket.scope.get("extensions", {})
        ):
            response = problem(error, bearer=not isinstance(self.auth, http.CookieAuth))
            await socket.send_denial_response(response)
        else:
            code = code or (1011 if error.status >= 500 else 1008)
            await self._close(socket, code, error.code[:123])

    async def _close(self, socket: WebSocket, code: int, reason: str | None = None):
        gone = WebSocketState.DISCONNECTED
        if socket.application_state is gone or socket.client_state is gone:
            return
        try:
            await socket.close(code, reason)
        except (RuntimeError, WebSocketDisconnect):
            logger.debug("WebSocket %s was already closed", self.handler.name)


class WebSockets(Plugin):
    """Serve raw WebSocket handlers and check their origin, credentials and inputs."""

    accepts = Socket
    services = (Context(WebSocket),)

    def __init__(self, *, origins: Iterable[str] = (), recheck: float = 15):
        if isinstance(origins, str):
            raise ValueError("Provide a list of origins such as https://app.example")
        if not math.isfinite(recheck) or recheck <= 0:
            raise ValueError("Use a finite positive interval")
        self.origins = frozenset(origin.rstrip("/").lower() for origin in origins)
        self.recheck = recheck

    def trusts(self, socket: WebSocket) -> bool:
        """Browsers attach cookies to foreign handshakes but always name their origin."""
        origin = socket.headers.get("origin")
        if origin is None or "*" in self.origins or origin.lower() in self.origins:
            return True
        host = urlsplit(origin).netloc.lower()
        return bool(host) and host == socket.headers.get("host", "").lower()

    def websocket_routes(self, runtime: Runtime) -> dict[str, _Endpoint]:
        errors = Errors()
        routes = {}
        for handler in runtime.plan.handlers_for(Socket):
            endpoint = _Endpoint(self, runtime, handler, errors)
            if handler.recipe.path in routes:
                raise handler.error(
                    "route", f"Conflicting {handler.recipe.path}", "Use a distinct path"
                )
            routes[handler.recipe.path] = endpoint
        return routes
