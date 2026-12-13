import asyncio
import json
import secrets
from time import time
from uuid import UUID

import jwt
import pytest
from starlette.websockets import WebSocketDisconnect

from examples.notes.changes import Changed, LiveNotes, changes
from mounted import App, Inject
from mounted.auth import JWT, Principal
from mounted.events import EventBus, Events, Realtime, Subscription
from mounted.sse import SSE

key = secrets.token_bytes(32)


def headers(subject="a", scope="notes:read"):
    token = jwt.encode(
        {"iss": "test", "aud": "app", "sub": subject, "exp": int(time()) + 120, "scope": scope},
        key,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def application():
    auth = JWT(key=key, issuer="test", audience="app", algorithm="HS256")
    app = App(
        plugins=[
            auth,
            Realtime(),
            SSE(),
            LiveNotes(),
            Subscription("/changes", changes, permission="notes:read", verify=auth.verify),
        ]
    )

    @app.post("/publish/{action}")
    async def publish(action: str, user: Inject[Principal], events: Inject[Events]) -> int:
        events.record(Changed(UUID(int=1), user.subject, action))
        return 1 if action != "failed" else "invalid"

    return app


def test_only_same_owner_and_committed_changes_are_delivered():
    with application().test() as client:
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/changes", headers=headers(scope="other")),
        ):
            pytest.fail("missing permission")
        with client.websocket_connect("/changes", headers=headers()) as ws:
            assert ws.receive_json()["type"] == "subscribed"
            assert client.post("/publish/failed", headers=headers()).status_code == 500
            assert client.post("/publish/foreign", headers=headers("b")).status_code == 200
            assert client.post("/publish/created", headers=headers()).status_code == 200
            assert ws.receive_json() == {"action": "created", "id": str(UUID(int=1))}


async def test_sse_frames_release_subscription_on_disconnect():
    app = application()
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/events/notes",
        "query_string": b"",
        "headers": [(b"authorization", headers()["Authorization"].encode())],
    }
    await incoming.put({"type": "http.request", "body": b""})
    async with app.runtime, asyncio.timeout(5):
        async with app.runtime.connection() as conn:
            bus = conn[EventBus]
            task = asyncio.create_task(app(scope, incoming.get, outgoing.put))
            start = await outgoing.get()
            assert b"text/event-stream" in dict(start["headers"])[b"content-type"]
            assert (await outgoing.get())["body"].startswith(b": connected")
            bus.publish(Changed(UUID(int=1), "a", "saved"))
            data = (await outgoing.get())["body"]
            assert json.loads(data.removeprefix(b"data: "))["action"] == "saved"
            await incoming.put({"type": "http.disconnect"})
            await task
            assert not bus._subscriptions
    assert (
        "text/event-stream"
        in app.openapi()["paths"]["/events/notes"]["get"]["responses"]["200"]["content"]
    )


def test_slow_consumer_is_detached():
    bus = EventBus()
    with bus.subscribe(changes, "a") as q:
        for i in range(100):
            bus.publish(Changed(UUID(int=i), "a", "save"))
        assert q.get_nowait() is None
        assert q.empty()
