"""Optional typed server-sent events. The handler's call stays open until its stream ends."""

import asyncio
import json
import logging
import math
from collections.abc import AsyncIterator, Iterable
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from time import monotonic
from typing import Annotated, ClassVar, Literal, get_args, get_origin

from starlette.requests import Request
from starlette.responses import Response

from . import Plugin, Runtime, http
from .auth import Access, Policy
from .http.adapter import Rejected, identity, prepare, public_errors, rejection
from .http.contract import INTERNAL, Contract
from .ownership import finish

logger = logging.getLogger("mounted.sse")

# Browsers send the last received id when they reconnect.
LastEventId = Annotated[str | None, http.Header("Last-Event-ID")]

_RESERVED = {"complete", "problem"}
_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class Reconnect(Exception):
    """End the stream without a terminal event, so that a browser opens it again."""


@dataclass(frozen=True)
class Event[T]:
    """Add an id, a name or a retry delay in milliseconds to one typed payload."""

    data: T
    id: str | None = None
    name: str | None = None
    retry: int | None = None

    def __post_init__(self):
        if self.name in _RESERVED:
            raise ValueError("complete and problem are reserved for the end of a stream")
        if any(value and set(value) & set("\r\n\0") for value in (self.id, self.name)):
            raise ValueError("Event ids and names are single lines")
        if self.retry is not None and self.retry < 0:
            raise ValueError("Invalid retry delay")


@dataclass(frozen=True)
class EventRoute(http.Route):
    stream: ClassVar[bool] = True

    def payload(self, annotation):
        (item,) = get_args(annotation)
        return get_args(item)[0] if get_origin(item) is Event else item

    def media(self, schema: dict) -> dict:
        string = {"type": "string"}
        data = {**string, "contentMediaType": "application/json", "contentSchema": schema}
        properties = {"data": data, "event": string, "id": string, "retry": {"type": "integer"}}
        return {"itemSchema": {"type": "object", "properties": properties, "required": ["data"]}}


def stream(
    path: str,
    *,
    method: Literal["GET", "POST"] = "GET",
    group: http.Routes | None = None,
    name: str | None = None,
    raises: Iterable[http.Error] = (),
    summary: str | None = None,
    description: str | None = None,
    tags: Iterable[str] = (),
    permissions: Iterable[str] = (),
    policies: Iterable[Policy] = (),
    strict_query: bool = True,
):
    """Publish a handler returning AsyncIterator[T] or AsyncIterator[Event[T]].

    Pass an http.group or the App itself as group to register a function there.
    """
    if method not in ("GET", "POST"):
        raise ValueError("Stream events over GET or POST")
    recipe = EventRoute(
        method,
        path,
        name,
        tuple(raises),
        summary=summary,
        description=description,
        tags=tuple(tags),
        access=Access.from_options(permissions, policies),
        media_type="text/event-stream",
        strict_query=strict_query,
    )
    return (group or http.Routes())._declare(recipe)


def _frame(data: bytes | None = None, *, name=None, id=None, retry=None) -> bytes:
    fields = {"event": name, "id": id, "retry": retry}
    lines = [f"{key}: {value}".encode() for key, value in fields.items() if value is not None]
    if data is not None:
        lines.append(b"data: " + data)
    return b"\n".join(lines) + b"\n\n"


class _End:
    """The producer has stopped. An error is published, a reconnect is silent."""

    def __init__(self, error: http.Error | None = None, *, reconnect: bool = False):
        self.error = error
        self.reconnect = reconnect


class _EventResponse(Response):
    media_type = "text/event-stream"

    def __init__(self, plugin: "SSE", runtime: Runtime, contract: Contract, request: Request):
        super().__init__(headers=_HEADERS)
        del self.headers["content-length"]
        self.plugin = plugin
        self.runtime = runtime
        self.contract = contract
        self.request = request
        self.identity = {}
        self.frames = asyncio.Queue(maxsize=1)
        self.prepared = asyncio.Event()

    def _encode(self, item) -> bytes:
        (declared,) = get_args(self.contract.handler.signature.return_annotation)
        if get_origin(declared) is not Event:
            return _frame(self.contract.render(item)[0])
        if not isinstance(item, Event):
            raise TypeError("Expected sse.Event")
        data, _ = self.contract.render(item.data)
        return _frame(data, name=item.name, id=item.id, retry=item.retry)

    async def _run(self) -> _End:
        handler = self.contract.handler
        try:
            async with self.runtime.call(handler) as call:
                values, context = await prepare(self.request, self.contract)
                self.identity = {k: v for k, v in context.items() if k is not Request}
                self.prepared.set()
                with public_errors(handler):
                    events = await call.invoke(values, context=context)
                    async with aclosing(events) if hasattr(events, "aclose") else nullcontext():
                        async for item in events:
                            await self.frames.put(self._encode(item))
            return _End()
        except Rejected as exc:
            return _End(exc.error)
        except Reconnect:
            return _End(reconnect=True)
        except Exception:
            logger.exception("Event stream %s failed", handler.name)
            return _End(INTERNAL)

    async def _produce(self):
        """Own the whole call in one task, so contexts opened by the handler stay in place."""
        try:
            await self.frames.put(await self._run())
        finally:
            self.prepared.set()

    async def _next(self, producer, idle: float) -> bytes | _End | None:
        """Return the next frame or None after an idle interval."""
        waiting = asyncio.create_task(self.frames.get())
        try:
            await asyncio.wait(
                {waiting, producer}, timeout=idle, return_when=asyncio.FIRST_COMPLETED
            )
            if waiting.done():
                return waiting.result()
        finally:
            waiting.cancel()
        if not producer.done():
            return None
        # A finished producer queued its end first. A cancelled one means shutdown.
        return _End(reconnect=True) if self.frames.empty() else self.frames.get_nowait()

    async def _verified(self) -> bool:
        try:
            return await identity(self.request, self.contract.auth) == self.identity
        except Rejected:
            return False
        except Exception:
            logger.exception("Event stream %s lost its verifier", self.contract.handler.name)
            return False

    async def _deliver(self, producer, scope, receive, send):
        # Never open a stream before its caller is verified and its input is valid.
        await self.prepared.wait()
        frame = await self._next(producer, self.plugin.open_after)
        if isinstance(frame, _End) and frame.error:
            await rejection(frame.error, self.contract)(scope, receive, send)
            return

        async def write(body: bytes, *, more_body=True):
            await send({"type": "http.response.body", "body": body, "more_body": more_body})

        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        interval = self.plugin.heartbeat
        checked = monotonic()
        if frame is None:
            await write(b": connected\n\n")
            frame = await self._next(producer, interval)
        while not isinstance(frame, _End):
            if monotonic() - checked >= interval:
                if not await self._verified():
                    frame = _End(reconnect=True)
                    break
                checked = monotonic()
            await write(b": keepalive\n\n" if frame is None else frame)
            frame = await self._next(producer, interval)
        if frame.error:
            last = _frame(json.dumps(frame.error.problem()).encode(), name="problem")
        else:
            last = b"" if frame.reconnect else _frame(b"{}", name="complete")
        await write(last, more_body=False)

    async def _disconnected(self, receive):
        # Until then the messages belong to the request body.
        await self.prepared.wait()
        while (await receive())["type"] != "http.disconnect":
            pass

    async def __call__(self, scope, receive, send):
        producer = asyncio.create_task(self._produce())
        delivery = asyncio.create_task(self._deliver(producer, scope, receive, send))
        disconnect = asyncio.create_task(self._disconnected(receive))

        async def settle():
            for task in (delivery, disconnect, producer):
                task.cancel()
            await asyncio.gather(delivery, disconnect, producer, return_exceptions=True)

        try:
            await asyncio.wait({delivery, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if delivery.done():
                delivery.result()
        finally:
            await finish(settle())


class SSE(Plugin):
    """Serve event streams next to the application's HTTP routes."""

    accepts = EventRoute

    def __init__(self, *, heartbeat: float = 15, open_after: float = 0.5):
        if any(not math.isfinite(x) or x <= 0 for x in (heartbeat, open_after)):
            raise ValueError("Use finite positive intervals")
        self.heartbeat = heartbeat
        self.open_after = open_after

    def validate_plan(self, plan):
        for handler in plan.handlers_for(EventRoute):
            annotation = handler.signature.return_annotation
            if get_origin(annotation) is not AsyncIterator or handler.recipe.payload(
                annotation
            ) in (bytes, http.Stream):
                raise handler.error(
                    "sse.result",
                    "Invalid event stream",
                    "Return AsyncIterator[T] or AsyncIterator[sse.Event[T]] with JSON payloads",
                )

    def endpoint(self, runtime: Runtime, contract: Contract):
        async def dispatch(request: Request):
            return _EventResponse(self, runtime, contract, request)

        return dispatch
