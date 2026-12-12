import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from mounted import App, BuildError, Context, Inject, Plugin, Service, http, needs
from mounted.cli import main
from mounted.inspection import inspect_app
from mounted.rpc import Channel, is_stream, rpc
from mounted.rpc.contract import generate
from mounted.sqlalchemy import Database, Transactions, repository
from mounted.testing.rpc import RpcTestClient, RpcTestError


@dataclass
class Actor:
    name: str


@dataclass
class Params:
    value: int


class Refused(Exception):
    pass


feed = rpc.namespace("feed", raises=[http.error(Refused, status=409, code="refused")])


def make(*plugins, **options):
    channel = Channel(
        "/channel",
        identity=Actor,
        authenticate=lambda ws, conn: Actor(ws.headers.get("user", "a")),
        **options,
    )
    return App(plugins=[channel, Context(Actor), *plugins])


class Events(Plugin, scope="call"):
    @feed.method("double")
    async def double(self, params: Params, actor: Inject[Actor]) -> int:
        return params.value * 2

    @feed.stream("read")
    async def read(self, params: Params, actor: Inject[Actor]) -> AsyncIterator[str]:
        yield actor.name
        if params.value == 1:
            raise Refused("secret")
        if params.value == 2:
            yield None


async def test_auth_validation_stream_failures_and_isolation():
    app = make(Events())
    async with (
        app.runtime,
        RpcTestClient(app, "/channel") as a,
        RpcTestClient(app, "/channel", headers={"user": "b"}) as b,
    ):
        with pytest.raises(RpcTestError, match="Invalid params"):
            await a.request("feed.read.open", {"value": 1, "actor": "b"})
        for value, peer, actor in [(1, a, "a"), (2, b, "b"), (0, a, "a")]:
            key = await peer.request("feed.read.open", {"value": value})
            assert await peer.next_notification() == ("feed.read", {**key, "payload": actor})
            _, end = await peer.next_notification()
            assert end["complete"] == (value == 0)
            if value:
                assert "secret" not in json.dumps(end)
                assert ("refused" if value == 1 else "internal_error") in json.dumps(end)
        assert await b.request("feed.double", {"value": 3}) == 6


class Unit:
    def setup(self, scope):
        scope.participate(self)
        self.rolled_back = False

    async def commit(self):
        raise RuntimeError("secret")

    async def rollback(self):
        self.rolled_back = True


async def test_terminal_success_requires_commit():
    units = []

    class Publisher(Plugin, scope="call"):
        unit = needs(Unit)

        @feed.stream("write")
        async def write(self, params: Params, actor: Inject[Actor]) -> AsyncIterator[str]:
            units.append(self.unit)
            yield "started"

    app = make(Publisher(), Service(Unit, scope="call"))
    async with app.runtime, RpcTestClient(app, "/channel") as peer:
        await peer.request("feed.write.open", {"value": 1})
        await peer.next_notification()
        _, end = await peer.next_notification()
        assert units[0].rolled_back and not end["complete"] and "secret" not in str(end)


class Records:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def save(self, value: int):
        await self.session.execute(text("insert into records values (:n)"), {"n": value})
        if value < 0:
            raise Refused


async def test_short_transactions_release_before_wait_and_keep_atomic_http(tmp_path):
    closed = asyncio.Event()

    class Writer(Plugin, scope="call"):
        records = needs(Records)

        @feed.stream("write")
        async def write(self, params: Params, actor: Inject[Actor]) -> AsyncIterator[int]:
            try:
                await self.records.save(params.value)
                yield params.value
                await asyncio.Event().wait()
            finally:
                closed.set()

    db = Database(
        f"sqlite+aiosqlite:///{tmp_path.as_posix()}/stream.db",
        pool_size=1,
        max_overflow=0,
        per_operation=is_stream,
    )
    app = make(Writer(), Events(), db, repository(Records, Records), max_pending=2)

    @app.post("/bad")
    async def bad(records: Inject[Records]) -> int:
        await records.save(44)
        return "invalid"

    testing = app.test()
    async with testing as client:
        async with testing.app.runtime.connection() as conn:
            engine = conn[AsyncEngine]
            async with conn[Transactions]() as session:
                await session.execute(text("create table records (n int)"))
        assert (await client.post("/bad")).status_code == 500
        async with RpcTestClient(testing.app, "/channel") as peer:
            key = await peer.request("feed.write.open", {"value": 7})
            assert (await peer.next_notification())[1]["payload"] == 7
            assert engine.pool.checkedout() == 0
            assert await peer.request("feed.double", {"value": 2}) == 4
            await peer.request("feed.write.open", {"value": -1})
            assert not (await peer.next_notification())[1]["complete"]
            async with engine.connect() as c:
                assert list(await c.scalars(text("select n from records"))) == [7]
            await peer.request("feed.write.cancel", key)
            assert closed.is_set()
        assert engine.pool.checkedout() == 0


def test_preflight_guards_raw_session_and_result():
    class Bad(Plugin):
        @feed.stream("bad")
        async def bad(
            self, params: Params, actor: Inject[Actor], db: Inject[AsyncSession]
        ) -> AsyncIterator[int]:
            yield 1

    with pytest.raises(BuildError, match="retains AsyncSession"):
        make(Bad(), Database("sqlite+aiosqlite://", per_operation=is_stream)).build()

    class Broken(Plugin):
        @feed.stream("broken")
        async def broken(self, params: Params, actor: Inject[Actor]) -> int:
            return 0

    with pytest.raises(BuildError, match="AsyncIterator"):
        make(Broken()).build()


def test_contract_and_generated_client(tmp_path, monkeypatch):
    app = make(Events())
    spec = app.openrpc()
    assert spec == make(Events()).openrpc()
    assert "Actor" not in str(spec)
    assert spec["x-rpc-streams"][0]["x-problems"][0]["code"] == "refused"
    monkeypatch.setattr(__import__(__name__), "example", app, raising=False)
    args = [
        "rpc",
        f"{__name__}:example",
        "--schema",
        str(tmp_path / "rpc.json"),
        "--typescript",
        str(tmp_path / "rpc.ts"),
    ]
    assert main(args) == main([*args, "--check"]) == 0
    (tmp_path / "rpc.ts").write_text("stale")
    assert main([*args, "--check"]) == 1


@pytest.mark.skipif(not os.getenv("MOUNTED_TEST_TYPESCRIPT"), reason="enable TypeScript checks")
def test_typescript_stream(tmp_path):
    path = tmp_path / "rpc.ts"
    path.write_text(
        generate(make(Events()).openrpc())
        + """
class Fake {
  static OPEN=1
  readyState=1
  onopen!:()=>void
  onmessage!:(event:{data:string})=>void
  constructor(){ queueMicrotask(()=>this.onopen()) }
  send(data:string){
    const {id,method}=JSON.parse(data)
    queueMicrotask(()=>{
      const send=(x:unknown)=>this.onmessage({data:JSON.stringify(x)})
      if(method==="feed.read.open"){
        send({id,result:{streamId:"a"}})
        send({method:"feed.read",params:{streamId:"a",payload:"ok"}})
        send({method:"feed.read",params:{streamId:"a",complete:true}})
      }else send({id,result:4})
    })
  }
}
globalThis.WebSocket=Fake as unknown as typeof WebSocket
async function test(){
  const c=await RpcClient.connect({baseUrl:"ws://test"})
  const s=await c.feed.read({value:2})
  const v=await s.next()
  if(v.value!=="ok"||!(await s.next()).done || await c.feed.double({value:2})!==4) throw Error()
  console.log("complete")
}
void test()
""",
        encoding="utf-8",
    )
    subprocess.run(
        [
            shutil.which("npx"),
            "--yes",
            "--package",
            "typescript@5.9.3",
            "tsc",
            "--strict",
            "--target",
            "ES2022",
            "--module",
            "commonjs",
            "--lib",
            "ES2023,DOM,ESNext.Disposable",
            str(path),
        ],
        check=True,
    )
    assert b"complete" in subprocess.check_output(["node", str(path.with_suffix(".js"))])


def test_group_metadata_and_dependency_tree():
    group = http.group("/v1", tags=["items"]).group(
        "/items",
        raises=[
            http.error(
                Refused,
                status=409,
                code="refused",
                title="Unavailable",
                type_base="https://example.test/",
            )
        ],
    )

    class A:
        pass

    class B:
        def __init__(self, shared: A):
            pass

    class Handlers(Plugin):
        @group.get("", name="list_items")
        async def all(self, a: Inject[A], b: Inject[B]) -> list[int]:
            return []

    app = App(plugins=[Handlers(), Service(A), Service(B)])
    op = app.openapi()["paths"]["/v1/items"]["get"]
    assert op["tags"] == ["items"] and "409" in op["responses"] and op["summary"] == "List Items"
    assert "https://example.test/refused" in str(op) and "Unavailable" in str(op)
    assert "A (shared)" in inspect_app(app, "list_items")


def test_direct_bindings_are_isolated():
    from mounted.testing import bind

    class View(Plugin):
        actor = needs(Actor)

    declaration = View()
    assert bind(declaration, actor=Actor("a")).actor.name == "a"
    with pytest.raises(RuntimeError):
        _ = declaration.actor
    with pytest.raises(TypeError):
        bind(declaration)


def test_database_cli_without_lifespan(tmp_path, monkeypatch):
    folder = tmp_path / "migrations"
    (folder / "versions").mkdir(parents=True)
    (folder / "env.py").write_text("""from alembic import context
from sqlalchemy import MetaData
context.configure(connection=context.config.attributes["connection"],target_metadata=MetaData())
with context.begin_transaction():
    context.run_migrations()
""")
    (folder / "versions/001_init.py").write_text("""revision='001'
down_revision=None
def upgrade(): pass
def downgrade(): pass
""")
    app = App(
        plugins=[Database(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/test.db", migrations=folder)]
    )
    monkeypatch.setattr(__import__(__name__), "example", app, raising=False)
    args = ["db", f"{__name__}:example"]
    with pytest.raises(RuntimeError, match="upgrade head"), app.test():
        pass
    assert main([*args, "upgrade", "head"]) == 0
    assert main([*args, "check"]) == 0
    with app.test() as client:
        assert client.get("/openapi.json").status_code == 200
    assert main([*args, "downgrade", "base"]) == 0
    assert main([*args, "check"]) == 1


async def test_busy_stream_can_be_cancelled_and_disconnect_releases_next_stream():
    exits = []

    class Waiting(Plugin):
        @feed.stream("wait")
        async def wait(self, params: Params, actor: Inject[Actor]) -> AsyncIterator[int]:
            try:
                yield params.value
                await asyncio.Event().wait()
            finally:
                exits.append(params.value)

    app = make(Waiting(), Events(), max_pending=1)
    async with app.runtime:
        async with RpcTestClient(app, "/channel") as peer:
            handle = await peer.request("feed.wait.open", {"value": 1})
            await peer.next_notification()
            with pytest.raises(RpcTestError, match="Busy"):
                await peer.request("feed.double", {"value": 2})
            await peer.request("feed.wait.cancel", handle)
            assert exits == [1]
            await peer.request("feed.wait.open", {"value": 2})
            await peer.next_notification()
        assert exits == [1, 2]
