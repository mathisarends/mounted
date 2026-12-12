import asyncio

import pytest

from examples.app.identity import ALICE, Actor, LoginRequired
from examples.app.main import app as tasks
from examples.app.with_rpc import app as rpc_app
from mounted import App, BuildError, Inject, Plugin, Service, http

pytest_plugins = ["mounted.testing.pytest"]


class Store:
    def __init__(self):
        self.items = []


class Group(Plugin):
    services = (Service(Store),)


class Feature(Plugin):
    plugins = (Group(),)


app = App(plugins=[Feature()])


@app.post("/write")
def write(store: Inject[Store]) -> int:
    store.items.append(1)
    return len(store.items)


@pytest.fixture
def mounted_app():
    return app


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def mounted_overrides(store):
    return {Store: store}


def test_sync_fixture_enters_lifespan_and_uses_supplied_instance(mounted_client, store):
    assert mounted_client.post("/write").json() == 1
    assert store.items == [1]


async def test_async_fixture(mounted_async_client, store):
    assert (await mounted_async_client.post("/write")).json() == 1
    assert store.items == [1]


async def test_concurrent_tests_on_already_running_app():
    from httpx2 import ASGITransport, AsyncClient

    async def run(seed):
        temp = Store()
        temp.items.extend(range(seed))
        async with app.test(overrides={Store: temp}) as client:
            return (await client.post("/write")).json()

    async with (
        app.runtime,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://live") as live,
    ):
        assert (await live.post("/write")).json() == 1
        assert await asyncio.gather(run(3), run(7)) == [4, 8]
        assert (await live.post("/write")).json() == 2

    with app.test() as fresh:
        assert fresh.post("/write").json() == 1


async def test_factory_override_keeps_call_lifetime_and_runs_cleanup_on_failure():
    events = []

    class Offline:
        def __init__(self):
            raise AssertionError("real provider opened")

    class Fake:
        def setup(self, scope):
            events.append(self)
            scope.effect(lambda: events.append("closed"))

    async def make() -> Fake:
        return Fake()

    local = App(plugins=[Service(Offline, scope="call")])

    @local.get("/")
    def read(dep: Inject[Offline]) -> int:
        return 1

    with pytest.raises(RuntimeError, match="test failure"):
        async with local.test(overrides={Offline: make}) as client:
            for _ in range(2):
                assert (await client.get("/")).json() == 1
            raise RuntimeError("test failure")
    assert len(events) == 4 and events[0] is not events[2]
    assert events[1::2] == ["closed", "closed"]
    with pytest.raises(ValueError, match="call-scoped"):
        local.test(overrides={Offline: Fake()})


def test_overrides_cannot_silently_remove_auth_or_miss_a_key():
    with pytest.raises(BuildError, match="Unknown service"):
        tasks.test(overrides={str: "oops"})
    with pytest.raises(ValueError, match="context"):
        tasks.test(overrides={Actor: ALICE})
    with pytest.raises(ValueError, match="key"):
        app.test(overrides={Store: Service(str)})
    fake = http.bearer(
        Actor, lambda _: ALICE, error=http.error(LoginRequired, status=401, code="login_required")
    )
    path = "/tasks/00000000-0000-0000-0000-000000000001"
    with tasks.test(overrides={Actor: fake}) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer test"}).status_code == 200
    with tasks.test(headers={"Authorization": "Bearer test"}) as original:
        assert original.get(path).status_code == 401


def test_sync_sdk_supports_websockets_and_real_app_shutdown():
    events = []

    class Listener(Plugin):
        def setup(self, scope):
            scope.effect(lambda: events.append("closed"))

    with App(plugins=[Listener()]).test():
        assert not events
    assert events == ["closed"]
    with (
        rpc_app.test(headers={"Authorization": "Bearer demo-alice"}) as client,
        client.websocket_connect("/rpc") as ws,
    ):
        ws.send_json(
            {
                "id": 1,
                "method": "tasks.get",
                "params": {"task_id": "00000000-0000-0000-0000-000000000001"},
            }
        )
        assert ws.receive_json()["result"]["status"] == "open"
