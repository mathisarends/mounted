"""Optional tool adapters. The host supplies identity and owns the Mounted lifespan."""

import inspect
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from pydantic import ConfigDict, TypeAdapter, ValidationError, create_model

from . import Context, Handler, Plugin, Runtime, registration
from .auth import Access, LoginRequired, Policy, Principal
from .boundary import validate_result
from .ownership import resolve


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    channels: frozenset[str]
    access: Access
    readonly: bool
    needs = (Principal,)


def tool(
    name: str,
    *,
    description: str,
    channels: Iterable[str],
    permissions: Iterable[str],
    policies: Iterable[Policy] = (),
    readonly: bool = False,
):
    access = Access.from_options(permissions, policies)
    selected = frozenset(channels)
    if not selected or not selected <= {"mcp", "harnessed"} or not access.permissions:
        raise ValueError("Choose explicit tool channels and at least one permission")
    if not re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,63}", name):
        raise ValueError("Use a portable tool name")
    return registration(Tool(name, description, selected, access, readonly))


class Tools(Plugin):
    accepts = Tool

    def validate_plan(self, plan):
        for h in plan.handlers_for(Tool):
            keys = {
                n.declaration.key
                for n in plan.dependencies(h)
                if isinstance(n.declaration, Context)
            }
            if keys != {Principal}:
                raise h.error(
                    "tool.context", "Invalid tool identity", "Provide a Principal context"
                )
            h.recipe.access.validate(h, Principal)
            if h.signature.return_annotation is inspect.Signature.empty:
                raise h.error("tool.output", "Missing result", "Annotate the tool result")
            try:
                _Binding(h)
            except (TypeError, ValueError) as exc:
                raise h.error(
                    "tool.schema", "Invalid tool schema", "Use JSON-compatible types"
                ) from exc


class ToolFailure(Exception):
    """Only public codes cross the protocol boundary."""


class _Binding:
    def __init__(self, handler: Handler):
        self.handler = handler
        self.input = create_model(
            handler.name + "Input",
            __config__=ConfigDict(extra="forbid"),
            **{
                p.name: (p.annotation, ... if p.default is p.empty else p.default)
                for p in handler.signature.parameters.values()
            },
        )
        self.schema = self.input.model_json_schema()
        self.output = TypeAdapter(handler.signature.return_annotation)

    async def invoke(self, runtime, identity, arguments):
        try:
            async with runtime.call(self.handler) as call:
                actor = await resolve(identity())
                if not isinstance(actor, Principal):
                    raise LoginRequired
                try:
                    validated = self.input.model_validate(arguments, extra="forbid")
                except ValidationError as exc:
                    raise ToolFailure("invalid_input") from exc
                values = {k: getattr(validated, k) for k in self.input.model_fields}
                if not await self.handler.recipe.access.allows(self.handler, actor, values):
                    raise ToolFailure("forbidden")
                result = await call.invoke(values, context={Principal: actor})
                checked = validate_result(
                    self.output, self.handler.signature.return_annotation, result
                )
                return self.output.dump_json(checked, warnings="error", by_alias=True).decode()
        except LoginRequired:
            raise ToolFailure("login_required") from None
        except ToolFailure:
            raise
        except Exception:
            raise ToolFailure("internal_error") from None


def _bindings(runtime, channel):
    return {
        h.name: _Binding(h) for h in runtime.plan.handlers_for(Tool) if channel in h.recipe.channels
    }


def mcp_server(runtime: Runtime, identity: Callable, *, name: str = "mounted"):
    """Build an MCP server for one trusted session. Resolve its principal on every call."""
    from mcp.server import Server
    from mcp.types import CallToolResult, ListToolsResult, TextContent
    from mcp.types import Tool as MCPTool

    bindings = _bindings(runtime, "mcp")

    async def list_tools(ctx, params):
        return ListToolsResult(
            tools=[
                MCPTool(name=key, description=b.handler.recipe.description, input_schema=b.schema)
                for key, b in bindings.items()
            ]
        )

    async def call_tool(ctx, params):
        try:
            binding = bindings.get(params.name)
            if binding is None:
                raise ToolFailure("unknown_tool")
            public = await binding.invoke(runtime, identity, params.arguments or {})
            return CallToolResult(content=[TextContent(type="text", text=public)])
        except ToolFailure as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)

    return Server(name, on_list_tools=list_tools, on_call_tool=call_tool)


def harnessed_plugin(runtime: Runtime, identity: Callable):
    """Publish only explicitly selected methods to a Harnessed agent."""
    from harnessed import Plugin as AgentPlugin
    from harnessed import tool as agent_tool
    from harnessed.tools import ToolError

    def method(binding):
        declaration = binding.handler.recipe

        async def invoke(self, *args, **kwargs):
            try:
                arguments = signature.bind(*args, **kwargs).arguments
                return json.loads(await binding.invoke(runtime, identity, arguments))
            except ToolFailure as exc:
                raise ToolError(str(exc)) from None

        signature = binding.handler.signature
        invoke.__name__ = declaration.name
        invoke.__signature__ = signature.replace(
            parameters=[
                inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
                *signature.parameters.values(),
            ]
        )
        invoke.__annotations__ = {p.name: p.annotation for p in signature.parameters.values()}
        invoke.__annotations__["return"] = signature.return_annotation
        return agent_tool(
            name=declaration.name,
            description=declaration.description,
            readonly=declaration.readonly,
        )(invoke)

    namespace = {
        f"mounted_{name}": method(binding)
        for name, binding in _bindings(runtime, "harnessed").items()
    }
    return type("MountedTools", (AgentPlugin,), namespace)()
