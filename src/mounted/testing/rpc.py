"""Small asynchronous ASGI peer for exercising a real Mounted channel in tests."""

import asyncio
import json
from itertools import count


class RpcTestError(Exception):
    def __init__(self, error):
        self.error = error
        self.code = error.get("data", {}).get("code", error["code"])
        super().__init__(error["message"])


class RpcTestConnectionClosed(Exception):
    pass


class RpcTestClient:
    def __init__(self, app, path, *, headers=None):
        self.app = app
        self.scope = {
            "type": "websocket",
            "path": path,
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }
        self._incoming = asyncio.Queue()
        self._notifications = asyncio.Queue()
        self._requests = {}
        self._sequence = count(1)
        self._close = None

    async def __aenter__(self):
        self._close = asyncio.get_running_loop().create_future()
        self._incoming.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.create_task(self.app(self.scope, self._incoming.get, self._send))
        self._task.add_done_callback(lambda _: self._disconnect(None))
        return self

    def _disconnect(self, reason):
        if not self._close.done():
            self._close.set_result(reason)
            self._notifications.put_nowait(None)
            for future in self._requests.values():
                if not future.done():
                    future.set_exception(RpcTestConnectionClosed())

    async def _send(self, message):
        if message["type"] == "websocket.close":
            self._disconnect((message["code"], message.get("reason", "")))
        if message["type"] == "websocket.send":
            frame = json.loads(message["text"])
            if "method" in frame:
                self._notifications.put_nowait((frame["method"], frame["params"]))
            elif (future := self._requests.get(frame["id"])) and not future.done():
                future.set_result(frame)

    async def request(self, method, params, *, timeout_seconds=5):
        if self._close.done():
            raise RpcTestConnectionClosed
        key = next(self._sequence)
        future = asyncio.get_running_loop().create_future()
        self._requests[key] = future
        try:
            request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
            self._incoming.put_nowait({"type": "websocket.receive", "text": json.dumps(request)})
            frame = await asyncio.wait_for(future, timeout_seconds)
            if "error" in frame:
                raise RpcTestError(frame["error"])
            return frame["result"]
        finally:
            del self._requests[key]

    async def next_notification(self, *, timeout_seconds=5):
        result = await asyncio.wait_for(self._notifications.get(), timeout_seconds)
        if result is None:
            raise RpcTestConnectionClosed
        return result

    async def closed(self, timeout_seconds=5):
        return await asyncio.wait_for(asyncio.shield(self._close), timeout_seconds)

    async def __aexit__(self, *exc):
        self._incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self._task, 5)
