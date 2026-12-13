"""Asynchronous ASGI peer for event streams. Ordinary test clients buffer endless responses."""

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class SseTestEvent:
    data: Any
    name: str = "message"
    id: str | None = None
    retry: int | None = None


class SseTestStreamEnded(Exception):
    pass


class SseTestClient:
    """Open one stream and read its events. Start the application's runtime first."""

    def __init__(self, app, path, *, method="GET", headers=None, json_body=None):
        url = urlsplit(path)
        self.app = app
        self.scope = {
            "type": "http",
            "method": method,
            "path": unquote(url.path),
            "query_string": url.query.encode(),
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self._body = b"" if json_body is None else json.dumps(json_body).encode()
        self._incoming = asyncio.Queue()
        self._chunks = asyncio.Queue()
        self._buffer = b""
        self._started = asyncio.Event()

    async def __aenter__(self):
        self._incoming.put_nowait({"type": "http.request", "body": self._body})
        self._task = asyncio.create_task(self.app(self.scope, self._incoming.get, self._send))
        self._task.add_done_callback(self._finished)
        await asyncio.wait_for(self._started.wait(), 5)
        if self.status is None:
            await self._task
        return self

    async def __aexit__(self, *exc):
        self.disconnect()
        await asyncio.wait_for(self._task, 5)

    def _finished(self, _):
        self._started.set()
        self._chunks.put_nowait(None)

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode(): v.decode() for k, v in message["headers"]}
            self._started.set()
        else:
            self._chunks.put_nowait(message.get("body", b""))

    def disconnect(self):
        self._incoming.put_nowait({"type": "http.disconnect"})

    async def next_frame(self, *, timeout_seconds: float | None = 5) -> str:
        """Return one raw frame, including comments such as keepalives."""
        while b"\n\n" not in self._buffer:
            chunk = await asyncio.wait_for(self._chunks.get(), timeout_seconds)
            if chunk is None:
                self._chunks.put_nowait(None)
                raise SseTestStreamEnded
            self._buffer += chunk
        frame, _, self._buffer = self._buffer.partition(b"\n\n")
        return frame.decode()

    async def next_event(self, *, timeout_seconds=5) -> SseTestEvent:
        """Skip comments. Keepalives do not extend the timeout."""
        async with asyncio.timeout(timeout_seconds):
            while True:
                frame = await self.next_frame(timeout_seconds=None)
                fields = dict(line.split(": ", 1) for line in frame.split("\n") if line[0] != ":")
                if "data" in fields:
                    return SseTestEvent(
                        json.loads(fields["data"]),
                        fields.get("event", "message"),
                        fields.get("id"),
                        int(fields["retry"]) if "retry" in fields else None,
                    )

    async def events(self) -> list[SseTestEvent]:
        """Read every remaining event of a stream that ends on its own."""
        result = []
        while True:
            try:
                result.append(await self.next_event())
            except SseTestStreamEnded:
                return result

    async def json(self):
        """Read the document of a refused stream."""
        await asyncio.wait_for(asyncio.shield(self._task), 5)
        body = self._buffer
        while (chunk := self._chunks.get_nowait()) is not None:
            body += chunk
        return json.loads(body)
