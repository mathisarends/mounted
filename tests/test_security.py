import asyncio

import pytest
from starlette.websockets import WebSocketDisconnect

from mounted import App, Plugin
from mounted.security import Protection, _Buckets


def app_with_limits(**options):
    app = App(plugins=[Protection(hosts=["testserver"], **options)])

    @app.post("/echo")
    async def echo(body: dict[str, int]) -> dict[str, int]:
        return body

    return app


async def test_protection_is_local_to_each_app_and_ignores_forwarding_headers():
    app = app_with_limits(burst=1, per_second=0.01)
    async with app.test() as first, app.test() as second:
        for host in ("testserver.invalid", "testserver:0", "testserver@invalid", "testserver:bad"):
            assert (await first.get("/", headers={"host": host})).status_code == 400
        for client in (first, second):
            result = await client.post(
                "/echo", json={"value": 3}, headers={"host": "TestServer:8080"}
            )
            assert result.json() == {"value": 3}
            assert result.headers["cache-control"] == "no-store"
            assert result.headers["x-frame-options"] == "DENY"
        denied = await first.get("/", headers={"x-forwarded-for": "192.0.2.1"})
        assert denied.status_code == 429
        assert int(denied.headers["retry-after"]) > 0
        assert denied.headers["content-type"] == "application/problem+json"
        assert denied.json()["code"] == "rate_limited"


async def test_streamed_and_declared_bodies_are_limited():
    async def chunks():
        yield b"12345"
        yield b"6789"

    async def slow():
        await asyncio.sleep(10)
        yield b"{}"

    app = app_with_limits(max_body=8, read_timeout=0.1)
    async with app.test() as client:
        for body in (b"123456789", chunks()):
            result = await client.post("/echo", content=body)
            assert result.status_code == 413
        for headers in (
            {"content-length": "-1"},
            {"content-length": "4"},
            {"content-length": "2", "transfer-encoding": "chunked"},
        ):
            result = await client.post("/echo", headers=headers, content=b"{}")
            assert result.status_code == 400
        assert (await client.post("/echo", content=slow())).status_code == 408
        assert (await client.post("/echo", json={"k": 1})).status_code == 200


def test_protection_checks_websocket_handshakes():
    class Socket(Plugin):
        protocol = "websocket"
        path = "/ws"

        def transport(self, runtime):
            async def accept(scope, receive, send):
                await receive()
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": 1000})

            return accept

    app = App(plugins=[Socket(), Protection(hosts=["testserver"], burst=1, per_second=0.01)])
    with app.test() as client:
        with (
            pytest.raises(WebSocketDisconnect) as invalid,
            client.websocket_connect("/ws", headers={"host": "other"}),
        ):
            pytest.fail("untrusted host")
        assert invalid.value.code == 1008
        with client.websocket_connect("/ws") as stream:
            assert stream.receive()["code"] == 1000
        with pytest.raises(WebSocketDisconnect) as limited, client.websocket_connect("/ws"):
            pytest.fail("rate limit exceeded")
        assert limited.value.code == 1008


def test_bucket_bound_and_refill():
    buckets = _Buckets(2, 0.5, 1)
    assert buckets.admit("a", 0) == buckets.admit("a", 0) == 0
    assert buckets.admit("a", 0) == 2
    assert buckets.admit("b", 1) == 3
    assert buckets.admit("a", 2) == 0
    assert buckets.admit("b", 6) == 0
    assert list(buckets.entries) == ["b"]


@pytest.mark.parametrize(
    "options",
    [
        {"hosts": []},
        {"hosts": ["localhost:8000"]},
        {"hosts": ["ok"], "per_second": float("inf")},
        {"hosts": ["ok"], "capacity": 0},
    ],
)
def test_bad_configuration(options):
    with pytest.raises(ValueError):
        Protection(**options)
