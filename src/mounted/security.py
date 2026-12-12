"""Opt-in edge controls for a single ASGI worker."""

import asyncio
import math
from collections import OrderedDict
from time import monotonic
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from . import Plugin, http


class _Buckets:
    def __init__(self, burst, per_second, capacity):
        self.rate = per_second
        self.burst = burst
        self.capacity = capacity
        self.entries = OrderedDict()

    def admit(self, peer, now):
        if peer not in self.entries and len(self.entries) >= self.capacity:
            _, last = next(iter(self.entries.values()))
            if now - last < self.burst / self.rate:
                return max(1, math.ceil(self.burst / self.rate - (now - last)))
            self.entries.popitem(last=False)
        available, last = self.entries.get(peer, (self.burst, now))
        available = min(self.burst, available + (now - last) * self.rate)
        wait = 0 if available >= 1 else math.ceil((1 - available) / self.rate)
        self.entries[peer] = (available if wait else available - 1, now)
        self.entries.move_to_end(peer)
        return wait


def _host(headers):
    values = headers.getlist("host")
    if (
        len(values) != 1
        or any(c in values[0] for c in "/?#@\\")
        or any(c.isspace() for c in values[0])
        or values[0].endswith(":")
    ):
        return None
    try:
        url = urlsplit("//" + values[0])
        if url.port == 0:
            return None
        return url.hostname
    except ValueError:
        return None


class Protection(Plugin):
    """Check exact host names and limit the peer supplied by the ASGI server."""

    def __init__(
        self,
        *,
        hosts: list[str],
        burst: int = 60,
        per_second: float = 10,
        max_body: int = 1_048_576,
        capacity: int = 10000,
        read_timeout: float = 10,
    ):
        if (
            not hosts
            or isinstance(hosts, str)
            or any(
                not h
                or any(c in h for c in "/?#@\\[]")
                or any(c.isspace() for c in h)
                or (":" in h and h.count(":") == 1)
                for h in hosts
            )
        ):
            raise ValueError("Provide trusted host names without a port")
        if min(burst, capacity, max_body) < 1 or any(
            x <= 0 or not math.isfinite(x) for x in (per_second, read_timeout)
        ):
            raise ValueError("Use finite positive limits")
        self.hosts = frozenset(h.lower() for h in hosts)
        self.max_body = max_body
        self.read_timeout = read_timeout
        self.burst, self.per_second, self.capacity = burst, per_second, capacity

    def wrap_asgi(self, app):
        buckets = _Buckets(self.burst, self.per_second, self.capacity)

        async def protected(scope, receive, send):
            websocket = scope["type"] == "websocket"

            async def secure_send(message):
                if message["type"] == "http.response.start":
                    headers = MutableHeaders(scope=message)
                    headers["x-content-type-options"] = "nosniff"
                    headers["x-frame-options"] = "DENY"
                    headers["referrer-policy"] = "no-referrer"
                    headers.setdefault("cache-control", "no-store")
                await send(message)

            async def reject(status, code, extra=None):
                if websocket:
                    await send({"type": "websocket.close", "code": 1008})
                    return
                problem = http.Error(None, status, code)
                response = JSONResponse(
                    problem.problem(),
                    status_code=status,
                    headers=extra,
                    media_type="application/problem+json",
                )
                await response(scope, receive, secure_send)

            headers = Headers(scope=scope)
            if _host(headers) not in self.hosts:
                return await reject(400, "invalid_host")
            peer = (scope.get("client") or ("unknown",))[0]
            wait = buckets.admit(peer, monotonic())
            if wait:
                return await reject(429, "rate_limited", {"Retry-After": str(wait)})
            if websocket:
                return await app(scope, receive, send)

            lengths = headers.getlist("content-length")
            if lengths:
                if (
                    len(lengths) != 1
                    or "transfer-encoding" in headers
                    or len(lengths[0]) > 20
                    or not lengths[0].isascii()
                    or not lengths[0].isdigit()
                ):
                    return await reject(400, "invalid_length")
                if int(lengths[0]) > self.max_body:
                    return await reject(413, "body_too_large")

            body = bytearray()
            try:
                async with asyncio.timeout(self.read_timeout):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > self.max_body:
                            return await reject(413, "body_too_large")
                        body.extend(chunk)
                        if not message.get("more_body"):
                            break
            except TimeoutError:
                return await reject(408, "request_timeout")
            if lengths and int(lengths[0]) != len(body):
                return await reject(400, "invalid_length")
            delivered = False

            async def replay():
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await app(scope, replay, secure_send)

        return protected
