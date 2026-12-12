import json

import anyio
import pytest

from mounted import App, Context, Inject, Plugin, Service, needs
from mounted.agents import Tools, harnessed_plugin, mcp_server, tool
from mounted.auth import Principal


class Ledger:
    def __init__(self):
        self.calls = []


class Invocation:
    pass


class Feature(Plugin, scope="call"):
    ledger = needs(Ledger)
    invocation = needs(Invocation)

    @tool(
        "lookup",
        description="Look up an item",
        channels=["mcp", "harnessed"],
        permissions=["tools:read"],
        readonly=True,
    )
    async def lookup(self, number: int, user: Inject[Principal]) -> str:
        self.ledger.calls.append(self.invocation)
        return f"{user.subject}-{number}"

    @tool(
        "agent_only",
        description="Agent only",
        channels=["harnessed"],
        permissions=["other"],
        readonly=True,
    )
    async def other(self) -> str:
        return "other"


def application():
    return App(
        plugins=[
            Tools(),
            Feature(),
            Service(Ledger),
            Service(Invocation, scope="call"),
            Context(Principal),
        ]
    )


async def test_real_mcp_session_revalidates_identity_and_hides_internal_fields():
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    actor = Principal("alice", frozenset({"tools:read"}))
    app = application()
    async with app.runtime as runtime:
        server = mcp_server(runtime, lambda: actor)
        async with (
            create_client_server_memory_streams() as (client_io, server_io),
            anyio.create_task_group() as group,
        ):
            group.start_soon(server.run, *server_io, server.create_initialization_options())
            async with ClientSession(*client_io) as client:
                await client.initialize()
                result = await client.list_tools()
                assert [t.name for t in result.tools] == ["lookup"]
                assert "user" not in json.dumps(result.tools[0].input_schema)
                response = await client.call_tool("lookup", {"number": 7})
                assert json.loads(response.content[0].text) == "alice-7"
                forged = await client.call_tool("lookup", {"number": 7, "user": "bob"})
                assert forged.is_error
                actor = Principal("alice")
                denied = await client.call_tool("lookup", {"number": 7})
                assert denied.is_error and denied.content[0].text == "forbidden"
            group.cancel_scope.cancel()


async def test_real_harnessed_turn_uses_existing_store_and_fresh_call():
    from harnessed import Agent
    from harnessed.models import ModelChunk, ToolCall
    from harnessed.testing import ScriptedModel

    app = application()
    actor = Principal("agent", frozenset({"tools:read"}))
    async with app.runtime as runtime:
        plugin = harnessed_plugin(runtime, lambda: actor)
        for n in (1, 2):
            model = ScriptedModel([[ModelChunk(tool_call=ToolCall("lookup", {"number": n}))], "ok"])
            result = await Agent(model=model, plugins=[plugin]).run("lookup")
            assert f"agent-{n}" in result.tool_calls[0][1].content
        async with runtime.connection() as conn:
            assert len(set(conn[Ledger].calls)) == 2


def test_no_implicit_publication():
    with pytest.raises(ValueError):
        tool("bad", description="bad", permissions=[], channels=["mcp"])
