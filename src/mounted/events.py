"""Committed domain events with bounded, owner-filtered live subscriptions."""

import asyncio
import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from starlette.websockets import WebSocket, WebSocketDisconnect

from . import Call, Plugin, Service, http, needs
from .auth import LoginRequired, Principal
from .boundary import bearer_token
from .ownership import resolve


@dataclass(frozen=True)
class Feed[T]:
    event: type[T]
    owner: Callable[[T], str]
    public: Callable[[T], dict]


class EventBus:
    def __init__(self):
        self._subscriptions = {}

    @contextmanager
    def subscribe(self, feed: Feed, subject: str):
        queue = asyncio.Queue(maxsize=64)
        self._subscriptions[queue] = feed, subject
        try:
            yield queue
        finally:
            self._subscriptions.pop(queue, None)

    def publish(self, event):
        for queue, (feed, subject) in list(self._subscriptions.items()):
            if not isinstance(event, feed.event) or feed.owner(event) != subject:
                continue
            if queue.full():
                # Never block the writer. Terminate lagging clients so they can resync.
                del self._subscriptions[queue]
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(json.dumps(feed.public(event), allow_nan=False))

    def stream(self, feed: Feed, subject: str) -> http.EventStream:
        async def frames():
            with self.subscribe(feed, subject) as queue:
                yield b": connected\n\n"
                while True:
                    try:
                        message = await asyncio.wait_for(queue.get(), 15)
                    except TimeoutError:
                        yield b": keepalive\n\n"
                        continue
                    if message is None:
                        return
                    yield f"data: {message}\n\n".encode()

        return http.EventStream(frames())


class Events:
    def __init__(self, bus: EventBus):
        self._bus = bus
        self._pending = []

    def setup(self, scope: Call):
        scope.after_commit(self._send)

    def record(self, event):
        self._pending.append(event)

    def _send(self):
        for event in self._pending:
            self._bus.publish(event)


class Realtime(Plugin):
    services = (Service(EventBus), Service(Events, scope="call"))


class Subscription(Plugin):
    """One explicit, read-only WebSocket subscription per endpoint."""

    protocol = "websocket"
    bus = needs(EventBus)

    def __init__(self, path: str, feed: Feed, *, permission: str, verify: Callable):
        self.path, self.feed = path, feed
        self.permission, self.verify = permission, verify

    async def _identity(self, token):
        if not token:
            return None
        try:
            actor = await resolve(self.verify(token))
        except LoginRequired:
            return None
        if isinstance(actor, Principal) and self.permission in actor.permissions:
            return actor
        return None

    def transport(self, runtime):
        async def serve(scope, receive, send):
            socket = WebSocket(scope, receive, send)
            token = bearer_token(socket.headers)
            user = await self._identity(token)
            if user is None:
                await socket.close(code=1008)
                return
            async with runtime.connection() as connection:
                with connection[EventBus].subscribe(self.feed, user.subject) as queue:
                    await socket.accept()
                    await socket.send_json({"type": "subscribed"})
                    await self._listen(socket, queue, token, user)

        return serve

    async def _listen(self, socket, queue, token, user):
        async def disconnect():
            message = await socket.receive()
            if message["type"] != "websocket.disconnect":
                await socket.close(code=1008)
            raise WebSocketDisconnect

        try:
            async with asyncio.TaskGroup() as group:
                watcher = group.create_task(disconnect())
                try:
                    while True:
                        try:
                            message = await asyncio.wait_for(queue.get(), 15)
                        except TimeoutError:
                            message = ""
                        if await self._identity(token) != user:
                            await socket.close(code=1008)
                            return
                        if message is None:
                            await socket.close(code=1013)
                            return
                        if message:
                            await socket.send_text(message)
                finally:
                    watcher.cancel()
        except* WebSocketDisconnect:
            pass
