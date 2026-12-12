import asyncio
import json
from uuid import UUID

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from examples.app.identity import Actor, LoginRequired, verify
from examples.app.main import create_app
from examples.app.tasks.rpc import TasksRPC
from examples.app.with_rpc import app
from mounted import App, BuildError, Context, Inject, Plugin, Service, needs
from mounted.rpc import RPC, rpc

ALICE = {"Authorization": "Bearer demo-alice"}
BOB = {"Authorization": "Bearer demo-bob"}


def send(socket, method, task_id, **extra):
    socket.send_json(
        {"id": 7, "method": method, "params": {"task_id": str(UUID(int=task_id)), **extra}}
    )
    result = socket.receive_json()
    assert result["id"] == 7
    return result


def test_two_way_interoperability_and_http_contract_stability():
    baseline = create_app()
    assert json.dumps(baseline.openapi(), sort_keys=True) == json.dumps(
        app.openapi(), sort_keys=True
    )
    with (
        TestClient(baseline) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/rpc", headers=ALICE),
    ):
        pytest.fail("RPC available without an integration")
    with (
        TestClient(app) as client,
        client.websocket_connect("/rpc", headers=ALICE) as alice,
        client.websocket_connect("/rpc", headers=BOB) as bob,
    ):
        first = client.post(f"/tasks/{UUID(int=1)}/completion", headers=ALICE)
        assert first.status_code == 200
        assert send(alice, "tasks.get", 1) == {"id": 7, "result": first.json()}
        assert send(bob, "tasks.get", 1) == send(bob, "tasks.get", 999)
        assert send(bob, "tasks.complete", 1)["error"]["code"] == "task_missing"
        second = send(bob, "tasks.complete", 3)
        assert second["result"] == {"id": str(UUID(int=3)), "status": "done"}
        assert client.get(f"/tasks/{UUID(int=3)}", headers=BOB).json() == second["result"]
        assert send(alice, "tasks.get", 3)["error"]["code"] == "task_missing"
        assert send(alice, "tasks.complete", 2)["error"]["code"] == "task_blocked"
        assert send(alice, "tasks.complete", 3, actor="fake")["error"]["code"] == "invalid_input"
        assert send(alice, "health", 3)["error"]["code"] == "method_not_found"
        alice.send_text("bad json")
        assert alice.receive_json()["error"]["code"] == "invalid_input"
        assert send(alice, "tasks.get", 2)["result"]["status"] == "blocked"


@pytest.mark.parametrize(
    ("path", "headers"),
    [("/rpc", {}), ("/rpc", {"Authorization": "Bearer nope"}), ("/other", ALICE)],
)
def test_bad_handshake(path, headers):
    with (
        TestClient(app) as client,
        pytest.raises(WebSocketDisconnect) as error,
        client.websocket_connect(path, headers=headers),
    ):
        pytest.fail("accepted invalid identity or path")
    assert error.value.code == 1008


def test_rpc_is_explicit_and_credentials_are_rechecked():
    with pytest.raises(BuildError, match="No integration"):
        create_app(extra_plugins=[TasksRPC()]).build()

    checks = []

    async def revocable(token):
        checks.append(token)
        if len(checks) > 2:
            raise LoginRequired
        return await verify(token)

    endpoint = RPC("/rpc", identity=Actor, verify=revocable, denied=LoginRequired)
    with (
        TestClient(create_app(extra_plugins=[endpoint, TasksRPC()])) as client,
        client.websocket_connect("/rpc", headers=ALICE) as socket,
    ):
        assert send(socket, "tasks.get", 1)["result"]["status"] == "open"
        socket.send_json(
            {"id": 2, "method": "tasks.complete", "params": {"task_id": str(UUID(int=1))}}
        )
        assert socket.receive_json()["error"]["code"] == "login_required"
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
        assert client.get(f"/tasks/{UUID(int=1)}", headers=ALICE).json()["status"] == "open"


class Unit:
    def __init__(self, events: list):
        self.events = events
        self.fail = False

    def setup(self, scope):
        scope.participate(self)
        scope.effect(lambda: self.events.append("close"))

    async def commit(self):
        if self.fail:
            raise RuntimeError("sensitive details")
        self.events.append("commit")

    async def rollback(self):
        self.events.append("rollback")


class Probe(Plugin, scope="call"):
    unit = needs(Unit)

    @rpc.method("probe")
    async def run(self, action: str, actor: Inject[Actor]) -> str:
        self.unit.events.append((self, self.unit, actor))
        self.unit.fail = action == "fail"
        if action == "invalid":
            return []
        if action == "wait":
            self.unit.events[0].set()
            await asyncio.Event().wait()
        return "ok"


def probe(events):
    def store() -> list:
        return events

    return App(
        plugins=[
            Context(Actor),
            Service(list, store),
            Service(Unit, scope="call"),
            RPC("/rpc", identity=Actor, verify=verify, denied=LoginRequired),
            Probe(),
        ]
    )


def test_one_connection_gets_independent_handlers_and_units():
    log = []
    with TestClient(probe(log)) as client, client.websocket_connect("/rpc", headers=BOB) as socket:
        for index, action in enumerate(("ok", "fail", "invalid", "ok")):
            socket.send_json({"id": index, "method": "probe", "params": {"action": action}})
            expected = {"result": "ok"} if action == "ok" else {"error": {"code": "internal_error"}}
            assert socket.receive_json() == {"id": index, **expected}
            assert log[-2:] == ["commit" if action == "ok" else "rollback", "close"]
    assert len({record[0] for record in log[::3]}) == 4
    assert len({record[1] for record in log[::3]}) == 4


async def test_disconnect_cancels_active_method_and_rolls_back():
    ready = asyncio.Event()
    log = [ready]
    application = probe(log)
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    scope = {
        "type": "websocket",
        "path": "/rpc",
        "headers": [(b"authorization", b"Bearer demo-alice")],
    }
    await incoming.put({"type": "websocket.connect"})
    async with application.runtime, asyncio.timeout(3):
        task = asyncio.create_task(application(scope, incoming.get, outgoing.put))
        assert (await outgoing.get())["type"] == "websocket.accept"
        message = {"id": 1, "method": "probe", "params": {"action": "wait"}}
        await incoming.put({"type": "websocket.receive", "text": json.dumps(message)})
        await ready.wait()
        await incoming.put({"type": "websocket.disconnect", "code": 1000})
        await task
        assert outgoing.empty()
        assert log[-2:] == ["rollback", "close"]
