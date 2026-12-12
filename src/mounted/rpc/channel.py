"""Multiplexed JSON-RPC operations on one authenticated WebSocket."""

import asyncio
import inspect
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from typing import get_args, get_origin
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from .. import BuildError, Context, Handler, Plugin, Unavailable, http, registration
from ..auth import Access
from ..boundary import validate_result
from ..ownership import resolve


@dataclass(frozen=True)
class Operation:
    name: str
    stream: bool
    idempotent: bool
    raises: tuple[http.Error, ...]
    access: Access

    @property
    def needs(self):
        return self.access.needs


def is_stream(handler: Handler) -> bool:
    return isinstance(handler.recipe, Operation) and handler.recipe.stream


class Namespace:
    def __init__(self, name: str, *, raises=()):
        self.name = name
        self.raises = tuple(raises)

    def _declare(self, name, stream, *, raises=(), idempotent=False, permissions=(), policies=()):
        return registration(
            Operation(
                f"{self.name}.{name}",
                stream,
                idempotent,
                tuple(dict.fromkeys((*self.raises, *raises))),
                Access.from_options(permissions, policies),
            )
        )

    def stream(self, name, **options):
        return self._declare(name, True, **options)

    def method(self, name, **options):
        return self._declare(name, False, **options)


def failure(code: int, reason: str):
    return {
        "code": code,
        "message": reason.replace("_", " ").capitalize(),
        "data": {"code": reason},
    }


class Endpoint:
    def __init__(self, handler: Handler, identity: type):
        self.handler = handler
        self.recipe = handler.recipe
        if not re.fullmatch(r"[a-zA-Z_]\w*\.[a-zA-Z_]\w*", handler.name, re.ASCII):
            raise handler.error("rpc.name", "Invalid name", "Use namespace.method identifiers")
        self.recipe.access.validate(handler, identity)
        signature = handler.signature
        if list(signature.parameters) != ["params"]:
            raise handler.error(
                "rpc.params", "Invalid parameters", "Declare one typed params object"
            )
        annotation = signature.return_annotation
        if annotation is inspect.Signature.empty:
            raise handler.error("rpc.result", "Missing result", "Annotate the return type")
        if self.recipe.stream:
            if get_origin(annotation) is not AsyncIterator:
                raise handler.error("rpc.stream", "Invalid stream", "Return AsyncIterator[Event]")
            (annotation,) = get_args(annotation)
        self.annotation = annotation
        try:
            self.params = TypeAdapter(signature.parameters["params"].annotation)
            self.output = TypeAdapter(annotation)
            if self.params.json_schema().get("type") != "object":
                raise ValueError
            self.output.json_schema(mode="serialization")
        except (ValueError, TypeError) as exc:
            raise handler.error(
                "rpc.schema", "Invalid schema", "Declare an object and JSON result"
            ) from exc

    def encode(self, value):
        checked = validate_result(self.output, self.annotation, value)
        public = self.output.dump_python(checked, by_alias=True, mode="json", warnings="error")
        json.dumps(public, allow_nan=False)
        return public

    def error(self, exc):
        for mapping in self.recipe.raises:
            if isinstance(exc, mapping.exception):
                problem = mapping.problem()
                problem.pop("status", None)
                return {"code": -32000, "message": mapping.title, "data": {"problem": problem}}
        return failure(-32603, "internal_error")


class Channel(Plugin):
    protocol = "websocket"
    accepts = Operation

    def __init__(
        self,
        path: str,
        *,
        identity: type,
        authenticate: Callable,
        denied=(),
        expires_at: Callable | None = None,
        requires=(),
        max_pending: int = 32,
    ):
        self.path = path
        self.identity = identity
        self.authenticate = authenticate
        self.denied = tuple(denied)
        self.expires_at = expires_at
        self.requires = tuple(requires)
        self.max_pending = max_pending

    def validate_plan(self, plan):
        for key in self.requires:
            if key not in plan.providers or plan.providers[key].scope != "app":
                raise BuildError(
                    "rpc.auth",
                    "Channel",
                    self.authenticate,
                    f"Missing app service {key.__name__}",
                    "Bind an app-scoped authentication dependency",
                )
        if self.max_pending < 1:
            raise BuildError(
                "rpc.limit", "Channel", Channel, "Invalid limit", "Use a positive max_pending"
            )

    def transport(self, runtime):
        endpoints = {}
        errors = {}
        for h in runtime.plan.handlers_for(Operation):
            context = {
                n.declaration.key
                for n in runtime.requirements[h]
                if isinstance(n.declaration, Context)
            }
            if context != {self.identity}:
                raise h.error("rpc.context", "Invalid identity", "Inject the channel identity")
            for mapping in h.recipe.raises:
                if not (
                    400 <= mapping.status < 600 and re.fullmatch("[a-z][a-z0-9_]*", mapping.code)
                ):
                    raise h.error(
                        "rpc.error",
                        "Invalid public error",
                        "Use a 4xx/5xx status and a snake_case code",
                    )
                for key in (mapping.exception, mapping.code):
                    if not mapping.exception or errors.setdefault(key, mapping) != mapping:
                        raise h.error(
                            "rpc.error",
                            "Conflicting mapping",
                            "Use one problem per code and exception",
                        )
            endpoints[h.name] = Endpoint(h, self.identity)
        return Adapter(self, runtime, endpoints)


class Adapter:
    def __init__(self, channel, runtime, endpoints):
        self.channel = channel
        self.runtime = runtime
        self.endpoints = endpoints

    async def __call__(self, scope, receive, send):
        socket = WebSocket(scope, receive, send)
        try:
            async with self.runtime.connection() as connection:
                try:
                    actor = await resolve(self.channel.authenticate(socket, connection))
                except Exception as exc:
                    for error in self.channel.denied:
                        if isinstance(
                            exc, error.exception
                        ) and "websocket.http.response" in scope.get("extensions", {}):
                            await socket.send_denial_response(
                                JSONResponse(
                                    error.problem(),
                                    status_code=error.status,
                                    media_type="application/problem+json",
                                )
                            )
                            return
                    await socket.close(code=1008)
                    return
                if not isinstance(actor, self.channel.identity):
                    await socket.close(code=1008)
                    return
                expiry = self.channel.expires_at
                timeout = expiry(actor).timestamp() - time.time() if expiry else None
                await socket.accept()
                if timeout is not None and timeout <= 0:
                    await socket.close(code=4401, reason="credentials_expired")
                    return
                async with asyncio.timeout(timeout):
                    await Session(socket, self, actor).run()
        except TimeoutError:
            await socket.close(code=4401, reason="credentials_expired")
        except Unavailable:
            await socket.close(code=1012)
        except WebSocketDisconnect:
            return


class Session:
    def __init__(self, socket, adapter, actor):
        self.socket = socket
        self.adapter = adapter
        self.actor = actor
        self.requests = {}
        self.streams = {}
        self.write = asyncio.Lock()

    async def run(self):
        try:
            while True:
                message = await self.socket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                try:
                    request = json.loads(message.get("text") or "")
                except (ValueError, RecursionError):
                    await self.send(id=None, error=failure(-32700, "parse_error"))
                    continue
                await self.dispatch(request)
        finally:
            pending = (*self.requests.values(), *self.streams.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def send(self, **message):
        async with self.write:
            await self.socket.send_json({"jsonrpc": "2.0", **message})

    async def dispatch(self, message):
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str)
        ):
            await self.send(id=None, error=failure(-32600, "invalid_request"))
            return
        identifier = message.get("id")
        method = message["method"]
        params = message.get("params", {})
        if method == "$/cancelRequest" and isinstance(params, dict):
            target = params.get("id")
            if type(target) in (str, int) and (task := self.requests.get(target)):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if task.cancelled():
                    await self.send(id=target, error=failure(-32800, "request_cancelled"))
            return
        if "id" not in message:
            return
        if type(identifier) not in (str, int) or identifier in self.requests:
            await self.send(id=None, error=failure(-32600, "invalid_request"))
            return
        if method == "$/ping":
            await self.send(id=identifier, result=None)
            return
        name = (
            method.rsplit(".", 1)[0]
            if method.count(".") == 2 and method.endswith((".open", ".cancel"))
            else method
        )
        endpoint = self.adapter.endpoints.get(name)
        if endpoint is None or endpoint.recipe.stream != (method != name):
            await self.send(id=identifier, error=failure(-32601, "method_not_found"))
            return
        if method == name + ".cancel":
            if not isinstance(params, dict) or not isinstance(params.get("streamId"), str):
                await self.send(id=identifier, error=failure(-32602, "invalid_params"))
                return
            if (task := self.streams.get(params["streamId"])) and task.get_name() == name:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await self.send(id=identifier, result=None)
            return
        if len(self.requests) + len(self.streams) >= self.adapter.channel.max_pending:
            await self.send(id=identifier, error=failure(-32000, "busy"))
            return
        try:
            validated = endpoint.params.validate_python(params, extra="forbid")
        except ValidationError:
            await self.send(id=identifier, error=failure(-32602, "invalid_params"))
            return
        if endpoint.recipe.access.needs:
            try:
                allowed = await endpoint.recipe.access.allows(
                    endpoint.handler, self.actor, {"params": validated}
                )
            except Exception:
                await self.send(id=identifier, error=failure(-32603, "internal_error"))
                return
            if not allowed:
                await self.send(id=identifier, error=failure(-32003, "forbidden"))
                return
        if endpoint.recipe.stream:
            key = str(uuid4())
            await self.send(id=identifier, result={"streamId": key})
            tasks = self.streams
        else:
            key = identifier
            tasks = self.requests
        task = asyncio.create_task(self.invoke(endpoint, validated, key), name=name)
        tasks[key] = task
        task.add_done_callback(lambda done: tasks.pop(key, None))

    async def invoke(self, endpoint, params, key):
        try:
            try:
                async with self.adapter.runtime.call(endpoint.handler) as call:
                    result = await call.invoke(
                        {"params": params}, context={self.adapter.channel.identity: self.actor}
                    )
                    if endpoint.recipe.stream:
                        async with (
                            aclosing(result) if hasattr(result, "aclose") else nullcontext(result)
                        ) as events:
                            async for event in events:
                                await self.notify(endpoint, key, payload=endpoint.encode(event))
                    else:
                        result = endpoint.encode(result)
            except WebSocketDisconnect:
                return
            except Exception as exc:
                error = endpoint.error(exc)
                if endpoint.recipe.stream:
                    await self.notify(endpoint, key, complete=False, error=error)
                else:
                    await self.send(id=key, error=error)
                return
            if endpoint.recipe.stream:
                await self.notify(endpoint, key, complete=True)
            else:
                await self.send(id=key, result=result)
        except WebSocketDisconnect:
            return

    async def notify(self, endpoint, key, **frame):
        await self.send(method=endpoint.recipe.name, params={"streamId": key, **frame})
