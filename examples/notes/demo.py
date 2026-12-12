"""Run a complete Notes workflow locally with no account or external database."""

import asyncio
import importlib.util
import json
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time

import anyio
import jwt
from sqlalchemy.ext.asyncio import create_async_engine

from mounted import CallFinished, Plugin, hook
from mounted.agents import harnessed_plugin, mcp_server
from mounted.auth import JWT
from mounted.migrations import migrate
from mounted.sdk import generate
from mounted.sqlalchemy import Database

from . import create_app


async def prepare(url):
    engine = create_async_engine(url)
    try:
        await migrate(engine, Path(__file__).with_name("migrations"))
    finally:
        await engine.dispose()


async def tools(runtime, identify, note):
    from harnessed import Agent
    from harnessed.models import ModelChunk, ToolCall
    from harnessed.testing import ScriptedModel
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    args = {"note_id": note["id"]}
    server = mcp_server(runtime, identify)
    async with (
        create_client_server_memory_streams() as (client_io, server_io),
        anyio.create_task_group() as group,
    ):
        group.start_soon(server.run, *server_io, server.create_initialization_options())
        async with ClientSession(*client_io) as client:
            await client.initialize()
            response = await client.call_tool("get_note", args)
            if response.is_error or json.loads(response.content[0].text) != note:
                raise RuntimeError("MCP read failed")
            print("MCP read the same note")
        group.cancel_scope.cancel()

    model = ScriptedModel([[ModelChunk(tool_call=ToolCall("get_note", args))], "done"])
    agent = Agent(model=model, plugins=[harnessed_plugin(runtime, identify)])
    result = await agent.run("Read the note")
    if note["title"] not in result.tool_calls[0][1].content:
        raise RuntimeError("Harnessed read failed")
    print("Harnessed read the note using a separate invocation")


def run(directory: Path):
    url = f"sqlite+aiosqlite:///{directory.as_posix()}/demo.db"
    asyncio.run(prepare(url))
    key = secrets.token_bytes(32)
    auth = JWT(key=key, issuer="demo", audience="notes", algorithm="HS256")

    def issue(scope):
        return jwt.encode(
            {
                "iss": "demo",
                "aud": "notes",
                "exp": int(time()) + 120,
                "sub": "alice",
                "scope": scope,
            },
            key,
            algorithm="HS256",
        )

    access, delegated = issue("notes:read notes:write"), issue("tools:notes:read")
    done = Event()

    class Completion(Plugin):
        @hook(CallFinished)
        def finished(self, event):
            if event.name == "notes.activity" and event.succeeded:
                done.set()

    app = create_app(Database(url), auth, plugins=[Completion()])
    path = directory / "notes_client.py"
    path.write_text(generate(app.openapi(), "python"), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("notes_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    session = app.test()
    with session as http:
        client = module.Client(http, token=access)
        with http.websocket_connect(
            "/ws/notes", headers={"Authorization": f"Bearer {access}"}
        ) as ws:
            if ws.receive_json()["type"] != "subscribed":
                raise RuntimeError("Subscription failed")
            note = client.create(body={"title": "Mounted demo", "text": "Hello from the SDK"})
            print("Generated Python client created", note["title"])
            if ws.receive_json() != {"id": note["id"], "action": "created"}:
                raise RuntimeError("Unexpected event")
            print("WebSocket received the committed change")
        if not done.wait(timeout=15) or client.counts() != {"created": 1}:
            raise RuntimeError("Activity job did not finish")
        print("Background job updated the activity count")
        if client.page(title="demo")["items"] != [note]:
            raise RuntimeError("List mismatch")
        http.portal.call(tools, session.app.runtime, lambda: auth.verify(delegated), note)
        if http.get("/notes", headers={"Authorization": f"Bearer {delegated}"}).status_code != 403:
            raise RuntimeError("Unexpected delegated HTTP access")
        print("Tool credentials were denied HTTP access")


def main():
    with TemporaryDirectory() as temp:
        run(Path(temp))


if __name__ == "__main__":
    main()
