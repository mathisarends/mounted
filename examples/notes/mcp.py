"""Local stdio transport for one delegated identity per process."""

import asyncio
import os

from mcp.server.stdio import stdio_server

from mounted.agents import mcp_server

from .main import app, auth


async def serve():
    token = os.environ["MOUNTED_TOOL_TOKEN"]
    async with app.runtime as runtime, stdio_server() as streams:
        server = mcp_server(runtime, lambda: auth.verify(token), name="notes")
        await server.run(*streams, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(serve())
