"""Generate OpenRPC and a typed WebSocket client from one compiled registry."""

import inspect
import json
import re
from importlib.resources import files

from pydantic import TypeAdapter

from ..sdk import _model, _type


def document(adapter, info):
    codecs = [
        (codec, mode, codec)
        for ep in adapter.endpoints.values()
        for codec, mode in ((ep.params, "validation"), (ep.output, "serialization"))
    ]
    schemas, definitions = TypeAdapter.json_schemas(
        codecs, ref_template="#/components/schemas/{model}"
    )
    components = definitions.get("$defs", {})
    methods, streams = [], []
    string = {"type": "string"}
    handle = {"type": "object", "properties": {"streamId": string}, "required": ["streamId"]}
    for name, ep in adapter.endpoints.items():
        request = schemas[ep.params, "validation"]
        model = components[request["$ref"].split("/")[-1]] if "$ref" in request else request
        result = schemas[ep.output, "serialization"]
        params = [
            {"name": key, "schema": value, "required": key in model.get("required", [])}
            for key, value in model.get("properties", {}).items()
        ]
        entry = {
            "name": name,
            "params": params,
            "paramStructure": "by-name",
            "x-params": request,
            "x-idempotent": ep.recipe.idempotent,
            "result": {"name": "result", "schema": result},
            "x-problems": [e.problem() for e in ep.recipe.raises],
        }
        if ep.recipe.access.permissions:
            entry["x-permissions"] = list(ep.recipe.access.permissions)
        if description := inspect.getdoc(ep.handler.function):
            entry["description"] = description
        if ep.recipe.stream:
            streams.append(
                {**entry, "event": result, "open": name + ".open", "cancel": name + ".cancel"}
            )
            methods.append(
                {**entry, "name": name + ".open", "result": {"name": "stream", "schema": handle}}
            )
            methods.append(
                {
                    "name": name + ".cancel",
                    "paramStructure": "by-name",
                    "params": [{"name": "streamId", "schema": string, "required": True}],
                    "result": {"name": "result", "schema": {"type": "null"}},
                }
            )
        else:
            methods.append(entry)
    return {
        "openrpc": "1.3.2",
        "info": info,
        "servers": [
            {
                "name": "websocket",
                "url": "{baseUrl}" + adapter.channel.path,
                "variables": {"baseUrl": {"default": "ws://localhost:8000"}},
            }
        ],
        "methods": methods,
        "components": {"schemas": components},
        "x-rpc-streams": streams,
    }


def _camel(value):
    head, *tail = value.split("_")
    return head + "".join(x[:1].upper() + x[1:] for x in tail)


def generate(spec, client="RpcClient"):
    if not re.fullmatch(r"[a-zA-Z_]\w*", client, re.ASCII):
        raise ValueError("Invalid client class name")
    code = files(__package__).joinpath("client.ts.txt").read_text(encoding="utf-8")
    schemas = spec["components"]["schemas"]
    models = [_model(name, schema, True) for name, schema in sorted(schemas.items())]
    namespaces = {}
    streams = spec["x-rpc-streams"]
    internal = {s[k] for s in streams for k in ("open", "cancel")}
    methods = [m for m in spec["methods"] if m["name"] not in internal]
    for entry in [*methods, *streams]:
        name = entry["name"]
        namespace, method = map(_camel, name.split("."))
        args = _type(entry["x-params"], True)
        stream = "event" in entry
        output = _type(entry["result"]["schema"], True)
        if not stream and output == "null":
            output = "void"
        operation = "stream" if stream else "request"
        body = (
            f"  {method}(params: {args}, options?: RpcOptions) {{\n"
            f"    return this.socket.{operation}<{output}>({json.dumps(name)}, params, options)\n  }}"
        )
        ns = namespaces.setdefault(namespace, {})
        if method in ns or method in ("constructor", "socket"):
            raise ValueError("Conflicting RPC method names")
        ns[method] = body
    bindings = []
    for field, items in namespaces.items():
        kind = field[:1].upper() + field[1:]
        if (
            kind in schemas
            or kind == client
            or field in ("closed", "close", "socket", "constructor")
        ):
            raise ValueError("Conflicting RPC namespace")
        models.append(
            f"export class {kind} {{\n  constructor(private socket: RpcSocket) {{}}\n"
            + "\n".join(items.values())
            + "\n}"
        )
        bindings.append(f"  get {field}() {{ return new {kind}(this.socket) }}")
    path = spec["servers"][0]["url"].removeprefix("{baseUrl}")
    return (
        code.replace("__MODELS__", "\n\n".join(models))
        .replace("__BINDINGS__", "\n".join(bindings))
        .replace("__CLIENT__", client)
        .replace("__PATH__", json.dumps(path))
    )
