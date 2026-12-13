import asyncio
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema
from starlette.websockets import WebSocket

from examples.app.main import SEED
from examples.app.postgres import create_app
from examples.app.tasks.domain import Status
from examples.app.tasks.sql import metadata, tasks
from mounted import App, BuildError, CallFinished, Inject, Plugin, hook, is_stream, sse, ws
from mounted.sqlalchemy import Database, SQLAlchemyUnitOfWork, repository
from mounted.testing.sse import SseTestClient

ALICE = {"Authorization": "Bearer demo-alice"}
FIRST = f"/tasks/{SEED[0].id}"


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def database(request, tmp_path):
    options = {}
    if request.param == "postgres":
        url = os.environ.get("MOUNTED_TEST_DATABASE_URL")
        if not url:
            pytest.skip("Set MOUNTED_TEST_DATABASE_URL for PostgreSQL integration tests")
        # Work only in a unique schema created by this test.
        schema = "mounted_test_" + uuid4().hex
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(CreateSchema(schema))
        options = {"connect_args": {"server_settings": {"search_path": schema}}}
    else:
        url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/test.db"

    engine = create_async_engine(url, **options)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(insert(tasks), [asdict(task) for task in SEED])
        yield Database(url, **options), engine
    finally:
        await engine.dispose()
        if request.param == "postgres":
            async with admin.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True))
            await admin.dispose()


def test_database_is_lazy_and_credentials_stay_out_of_contracts():
    def offline():
        raise AssertionError("URL factory called before startup")

    app = create_app(Database(offline))
    assert "tasks.complete" in str(app.openapi())
    assert app.build() is app.build()


async def test_commit_is_visible_to_a_new_app_and_foreign_tasks_are_hidden(database):
    plugin, engine = database
    async with create_app(plugin).test(headers=ALICE) as client:
        for index in (1, 2):
            assert (await client.post(f"/tasks/{SEED[index].id}/completion")).status_code == (
                409 if index == 1 else 404
            )
        for _ in range(2):
            response = await client.post(FIRST + "/completion")
            assert response.json() == {"id": str(SEED[0].id), "status": "done"}
    async with create_app(plugin).test(headers=ALICE) as second:
        assert (await second.get(FIRST)).json()["status"] == "done"
    async with engine.connect() as conn:
        assert await conn.scalar(select(tasks.c.revision).where(tasks.c.id == SEED[0].id)) == 1


async def test_one_session_per_call_rolls_back_after_sql_execution_and_cancellation(database):
    plugin, engine = database
    app = App(plugins=[plugin])
    ready = asyncio.Event()
    sessions = []
    engines = []

    @app.post("/{mode}")
    async def write(
        mode: str,
        db: Inject[AsyncSession],
        unit: Inject[SQLAlchemyUnitOfWork],
        pool: Inject[AsyncEngine],
    ) -> int:
        assert db is unit.session
        sessions.append(db)
        engines.append(pool)
        await db.execute(update(tasks).values(status=Status.DONE))
        if mode == "cancel":
            ready.set()
            await asyncio.Event().wait()
        if mode == "error":
            raise RuntimeError("after SQL")
        return "invalid" if mode == "bad-result" else 1

    async with app.test() as client:
        for mode in ("error", "bad-result"):
            assert (await client.post("/" + mode)).status_code == 500
        task = asyncio.create_task(client.post("/cancel"))
        await asyncio.wait_for(ready.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with engine.connect() as conn:
            assert (
                list(await conn.scalars(select(tasks.c.id).where(tasks.c.status == Status.DONE)))
                == []
            )
        assert (await client.post("/ok")).json() == 1
        assert len(set(sessions)) == 4 and len(set(engines)) == 1
        assert all(not session.in_transaction() for session in sessions)
        assert engines[0].pool.checkedout() == 0


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_concurrent_retries_and_deferred_commit_failure(database):
    plugin, engine = database

    app = create_app(plugin)
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE delayed (id INTEGER UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        )

    reached = []

    @app.post("/deferred")
    async def deferred(session: Inject[AsyncSession]) -> str:
        await session.execute(text("INSERT INTO delayed VALUES (1), (1)"))
        reached.append(True)
        return "would have sent success"

    async with app.test(headers=ALICE) as client, asyncio.timeout(15):
        response = await client.post("/deferred")
        assert reached and response.status_code == 500
        assert response.json()["code"] == "internal_error" and "delayed" not in response.text
        results = await asyncio.gather(*(client.post(FIRST + "/completion") for _ in range(5)))
        assert all(r.status_code == 200 and r.json()["status"] == "done" for r in results)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM delayed")) == 0
        assert await conn.scalar(select(tasks.c.revision).where(tasks.c.id == SEED[0].id)) == 1


async def test_notes_rest_with_jwt_and_owner_isolation(database):
    import secrets
    from time import time

    import jwt

    from examples.notes import create_app as notes_app
    from mounted.auth import JWT
    from mounted.migrations import migrate

    plugin, engine = database
    revisions = Path(__file__).parents[1] / "examples/notes/migrations"
    await migrate(engine, revisions)
    await migrate(engine, revisions)

    key = secrets.token_bytes(32)
    auth = JWT(key=key, issuer="demo", audience="notes", algorithm="HS256")

    def credentials(subject, roles=()):
        value = jwt.encode(
            {
                "iss": "demo",
                "aud": "notes",
                "sub": subject,
                "exp": int(time()) + 600,
                "roles": list(roles),
                "scope": "notes:read notes:write notes:delete",
            },
            key,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {value}"}

    completed = asyncio.Queue()

    class Observer(Plugin):
        @hook(CallFinished)
        def done(self, event):
            if event.name == "notes.activity" and event.succeeded:
                completed.put_nowait(event)

    bob = credentials("bob", ["editor"])
    async with notes_app(plugin, auth, plugins=[Observer()]).test(
        headers=credentials("alice")
    ) as client:
        body = {"title": "first", "text": "a"}
        created = await client.post("/notes", json=body)
        assert created.status_code == 201 and "owner" not in created.json()
        path = created.headers["location"]
        assert (await client.get("/notes")).json() == [created.json()]
        assert (await client.get("/notes", headers=bob)).json() == []
        assert (await client.get("/notes/page", headers=bob)).json()["total"] == 0
        for title in ("second", "Second %", "third"):
            assert (await client.post("/notes", json={**body, "title": title})).status_code == 201
        page = (await client.get("/notes/page?limit=1&sort=-title")).json()
        assert page["total"] == 4 and page["next_offset"] == 1
        assert page["items"][0]["title"] == "third"
        assert (await client.get("/notes/page?title=SECOND")).json()["total"] == 2
        assert (await client.get("/notes/page?title=%25")).json()["total"] == 1
        assert (await client.get("/notes/page?offset=4")).json()["items"] == []
        for bad in ("sort=owner", "limit=101", "offset=-1"):
            assert (await client.get("/notes/page?" + bad)).status_code == 422
        assert (await client.put(path, headers=bob, json=body)).status_code == 404
        assert (await client.delete(path, headers=bob)).status_code == 404
        assert (await client.patch(path, json={"owner": "bob", "text": "b"})).status_code == 422
        assert (await client.patch(path, json={"text": "b"})).json()["text"] == "b"
        assert (await client.put(path, json=body)).json() == created.json()
        assert (await client.delete(path)).status_code == 403
        assert (
            await client.delete(path, headers=credentials("alice", ["editor"]))
        ).status_code == 204
        assert (await client.get(path)).status_code == 404
        async with asyncio.timeout(12):
            for _ in range(7):
                await completed.get()
        assert (await client.get("/activity")).json() == {"created": 4, "updated": 2, "deleted": 1}
        assert (await client.get("/activity", headers=bob)).json() == {}


class Numbers:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def read(self) -> int:
        return await self.session.scalar(text("select 7"))


def long_calls(app: App) -> None:
    @sse.stream("/stream", group=app)
    async def stream(numbers: Inject[Numbers]) -> AsyncIterator[int]:
        yield await numbers.read()
        await asyncio.sleep(60)

    @ws.route("/socket", group=app)
    async def socket(connection: Inject[WebSocket], numbers: Inject[Numbers]) -> None:
        await connection.accept()
        await connection.send_json(await numbers.read())
        await connection.receive_text()


async def test_open_streams_and_sockets_hold_no_connection(tmp_path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/long.db"
    database = Database(url, pool_size=1, max_overflow=0, per_operation=is_stream)
    app = App(plugins=[sse.SSE(), ws.WebSockets(), database, repository(Numbers, Numbers)])
    long_calls(app)
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    scope = {"type": "websocket", "path": "/socket", "query_string": b"", "headers": []}
    async with app.runtime, app.runtime.connection() as connection, asyncio.timeout(5):
        pool = connection[AsyncEngine].pool
        async with SseTestClient(app, "/stream") as client:
            assert (await client.next_event()).data == 7
            assert pool.checkedout() == 0
            serving = asyncio.create_task(app(scope, incoming.get, outgoing.put))
            assert (await outgoing.get())["type"] == "websocket.accept"
            assert (await outgoing.get())["text"] == "7"
            assert pool.checkedout() == 0
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await serving


@pytest.mark.parametrize("recipe", [sse.stream, ws.route])
def test_long_calls_cannot_retain_a_raw_session(recipe: Callable) -> None:
    plugins = [sse.SSE(), ws.WebSockets(), Database("sqlite+aiosqlite://", per_operation=is_stream)]
    app = App(plugins=plugins)

    @recipe("/long", group=app)
    async def long(session: Inject[AsyncSession]) -> AsyncIterator[int]:
        yield 1

    with pytest.raises(BuildError, match="retains AsyncSession"):
        app.build()
