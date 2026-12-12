"""A small, sequential request/reply protocol over authenticated WebSockets."""

import asyncio
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from starlette.websockets import WebSocket, WebSocketDisconnect

from .. import BuildError, Connection, Context, Handler, Plugin, Runtime, Unavailable
from ..boundary import bearer_token, validate_result
from ..ownership import resolve
from .rpc import Method


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int | str
    method: str
    params: dict[str, Any]


class Rejected(Exception):
    def __init__(self, code: str):
        self.code = code


@dataclass(frozen=True)
class Procedure:
    handler: Handler
    inputs: dict[str, TypeAdapter]
    output: TypeAdapter
    identity: type | None

    @classmethod
    def compile(cls, handler: Handler, runtime: Runtime, identity: type):
        contexts = {
            n.declaration.key
            for n in runtime.requirements[handler]
            if isinstance(n.declaration, Context)
        }
        if contexts - {identity}:
            raise handler.error(
                "rpc.context", "Unsupported context", "Use the endpoint's identity type"
            )
        handler.recipe.access.validate(handler, identity if contexts else None)
        if handler.signature.return_annotation is inspect.Signature.empty:
            raise handler.error("rpc.result", "Missing result type", "Annotate the method result")
        try:
            inputs = {
                p.name: TypeAdapter(p.annotation) for p in handler.signature.parameters.values()
            }
            output = TypeAdapter(handler.signature.return_annotation)
        except (ValueError, TypeError) as exc:
            raise handler.error(
                "rpc.schema", "Invalid RPC signature", "Use JSON-compatible types"
            ) from exc
        return cls(handler, inputs, output, identity if contexts else None)

    def validate(self, params):
        try:
            self.handler.signature.bind(**params)
            return {
                name: self.inputs[name].validate_python(value, extra="forbid")
                for name, value in params.items()
            }
        except (TypeError, ValidationError) as exc:
            raise Rejected("invalid_input") from exc

    async def execute(self, connection: Connection, request: Request, actor):
        async with connection.call(self.handler) as call:
            params = self.validate(request.params)
            access = self.handler.recipe.access
            if access.needs and not await access.allows(self.handler, actor, params):
                raise Rejected("forbidden")
            context = {self.identity: actor} if self.identity else {}
            try:
                result = await call.invoke(params, context=context)
            except Exception as exc:
                for mapping in self.handler.recipe.raises:
                    if isinstance(exc, mapping.exception):
                        raise Rejected(mapping.code) from exc
                raise
            checked = validate_result(self.output, self.handler.signature.return_annotation, result)
            public = self.output.dump_python(checked, mode="json", by_alias=True, warnings="error")
            return json.dumps({"id": request.id, "result": public}, allow_nan=False)


def failure(request_id, code):
    return json.dumps({"id": request_id, "error": {"code": code}})


class RPC(Plugin):
    protocol = "websocket"
    accepts = Method

    def __init__(self, path: str, *, identity: type, verify: Callable, denied: type[Exception]):
        self.path = path
        self.identity = identity
        self.verify = verify
        self.denied = denied

    def transport(self, runtime: Runtime):
        if not self.path.startswith("/") or "{" in self.path:
            raise BuildError(
                "rpc.path", "RPC", RPC, "Invalid endpoint", "Use a fixed absolute path"
            )
        procedures = {
            h.name: Procedure.compile(h, runtime, self.identity)
            for h in runtime.plan.handlers_for(Method)
        }
        return Adapter(self, runtime, procedures)


class Adapter:
    def __init__(self, plugin: RPC, runtime: Runtime, procedures: dict[str, Procedure]):
        self.plugin = plugin
        self.runtime = runtime
        self.procedures = procedures

    async def _authenticate(self, token: str):
        try:
            return await resolve(self.plugin.verify(token))
        except self.plugin.denied:
            return None

    async def _reply(self, connection, actor, text):
        try:
            request = Request.model_validate_json(text)
        except ValidationError:
            return failure(None, "invalid_input")
        procedure = self.procedures.get(request.method)
        if procedure is None:
            return failure(request.id, "method_not_found")
        try:
            return await procedure.execute(connection, request, actor)
        except Rejected as exc:
            return failure(request.id, exc.code)
        except Unavailable:
            raise
        except Exception:
            return failure(request.id, "internal_error")

    async def __call__(self, scope, receive, send):
        socket = WebSocket(scope, receive, send)
        token = bearer_token(socket.headers)
        if scope["path"] != self.plugin.path or token is None:
            await socket.close(code=1008)
            return
        try:
            async with self.runtime.connection() as connection:
                identity = await self._authenticate(token)
                if identity is None:
                    await socket.close(code=1008)
                    return
                await socket.accept()
                await self._serve(socket, connection, token, identity)
        except Unavailable:
            await socket.close(code=1012)

    async def _serve(self, socket, connection, token, identity):
        # Reading separately lets a disconnect interrupt a slow invocation.
        messages = asyncio.Queue(maxsize=16)

        async def read():
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect
                await messages.put(message.get("text") or "")

        try:
            async with asyncio.TaskGroup() as group:
                reader = group.create_task(read())
                try:
                    while True:
                        text = await messages.get()
                        actor = await self._authenticate(token)
                        if actor is None or actor != identity:
                            await socket.send_text(failure(None, "login_required"))
                            await socket.close(code=1008)
                            break
                        await socket.send_text(await self._reply(connection, actor, text))
                finally:
                    reader.cancel()
        except* WebSocketDisconnect:
            pass
        except* Unavailable:
            await socket.close(code=1012)
