"""Deterministic, single-file clients for Mounted's OpenAPI dialect."""

import json
import keyword
import re
from importlib.resources import files


def _identifier(name):
    value = re.sub("[^a-zA-Z0-9_]", "_", name)
    if (
        not value
        or value[0].isdigit()
        or keyword.iskeyword(value)
        or value in {"self", "constructor"}
    ):
        value = "api_" + value
    return value


def _type(schema, ts):
    if "const" in schema:
        return json.dumps(schema["const"]) if ts else f"Literal[{schema['const']!r}]"
    if "oneOf" in schema:
        return " | ".join(_type(item, ts) for item in schema["oneOf"])
    if "$ref" in schema:
        return _identifier(schema["$ref"].split("/")[-1])
    if "enum" in schema:
        if ts:
            return " | ".join(map(json.dumps, schema["enum"]))
        return "Literal[" + ", ".join(map(repr, schema["enum"])) + "]"
    if "anyOf" in schema:
        return " | ".join(_type(item, ts) for item in schema["anyOf"])
    kind = schema.get("type")
    if kind == "array":
        inner = _type(schema.get("items", {}), ts)
        return f"Array<{inner}>" if ts else f"list[{inner}]"
    if kind == "object":
        inner = schema.get("additionalProperties", {})
        value = _type(inner if isinstance(inner, dict) else {}, ts)
        return f"Record<string, {value}>" if ts else f"dict[str, {value}]"
    primitives = {
        "integer": ("int", "number"),
        "number": ("float", "number"),
        "string": ("str", "string"),
        "boolean": ("bool", "boolean"),
        "null": ("None", "null"),
    }
    return primitives.get(kind, ("Any", "unknown"))[ts]


def _model(name, schema, ts):
    if "properties" not in schema:
        prefix = "export type " if ts else "type "
        return f"{prefix}{name} = {_type(schema, ts)}"
    lines = [f"export interface {name} {{" if ts else f"class {name}(TypedDict):"]
    for field, info in schema["properties"].items():
        optional = field not in schema.get("required", [])
        kind = _type(info, ts)
        if ts:
            lines.append(f"  {json.dumps(field)}{'?' if optional else ''}: {kind}")
        else:
            if not field.isidentifier() or keyword.iskeyword(field):
                raise ValueError("Unsupported Python model field")
            lines.append(f"    {field}: " + (f"NotRequired[{kind}]" if optional else kind))
    if ts:
        lines.append("}")
    elif len(lines) == 1:
        lines.append("    pass")
    return "\n".join(lines)


def _operation(name, method, path, op, ts):
    params, values, names = [], [], set()

    def parameter(key, kind, required):
        var = _identifier(key)
        if var in names:
            raise ValueError("Ambiguous SDK argument")
        names.add(var)
        if ts:
            params.append(f"{var}{'' if required else '?'}: {kind}")
            return f"args.{var}"
        params.append(f"{var}: {kind}" + ("" if required else " | None = None"))
        return var

    for p in op.get("parameters", ()):
        var = parameter(p["name"], _type(p["schema"], ts), p["required"])
        values.append(f"[{json.dumps(p['in'])}, {json.dumps(p['name'])}, {var}]")

    content = next(v.get("content", {}) for k, v in op["responses"].items() if k.startswith("2"))
    if "application/json" in content:
        mode = "json"
        result = _type(content["application/json"]["schema"], ts)
    elif "text/event-stream" in content:
        mode, result = "events", ("ReadableStream<Uint8Array>" if ts else "Iterator[str]")
    elif any(item["schema"].get("format") == "binary" for item in content.values()):
        mode, result = "binary", ("ArrayBuffer" if ts else "bytes")
    else:
        mode, result = "empty", ("void" if ts else "None")
    args = [
        json.dumps(method.upper()),
        json.dumps(path),
        "[" + ", ".join(values) + "]",
        json.dumps(mode),
    ]
    if body := op.get("requestBody"):
        if "multipart/form-data" in body["content"]:
            field = next(iter(body["content"]["multipart/form-data"]["schema"]["properties"]))
            args.extend(
                [parameter("body", "Blob" if ts else "bytes", body["required"]), json.dumps(field)]
            )
        else:
            args.append(
                parameter(
                    "body",
                    _type(body["content"]["application/json"]["schema"], ts),
                    body["required"],
                )
            )
    joined = ", ".join(args)
    if ts:
        signature = "args: { " + ", ".join(params) + " }" if params else ""
        if params and all("?:" in p for p in params):
            signature += " = {}"
        return f"  {name}({signature}): Promise<{result}> {{\n    return this._call({joined})\n  }}"
    signature = ", *, " + ", ".join(params) if params else ""
    return f"    def {name}(self{signature}) -> {result}:\n        return self._call({joined})"


def generate(spec: dict, language: str) -> str:
    extension = {"python": "py", "typescript": "ts"}[language]
    ts = language == "typescript"
    source = (
        files(__package__).joinpath(f"client.{extension}.txt").read_text(encoding="utf-8").rstrip()
    )
    methods = {"_call", "_events", "_token", "_client", "baseUrl", "token", "then"}
    for path, operations in sorted(spec["paths"].items()):
        for method, operation in sorted(operations.items()):
            # Browser navigations (e.g. OAuth entry points) have no SDK result.
            if not any(status.startswith("2") for status in operation["responses"]):
                continue
            name = _identifier(operation["operationId"])
            if name in methods or name.startswith("__"):
                raise ValueError("Conflicting SDK operation names")
            methods.add(name)
            source += "\n\n" + _operation(name, method, path, operation, ts)
    if ts:
        source += "\n}"
    reserved = {
        "Client",
        "Problem",
        "TypedDict",
        "NotRequired",
        "Literal",
        "Any",
        "Iterator",
        "Array",
        "Record",
        "Promise",
        "Blob",
        "ReadableStream",
        "ArrayBuffer",
        "httpx2",
        "quote",
    }
    for raw, schema in sorted(spec["components"]["schemas"].items()):
        name = _identifier(raw)
        if name in reserved:
            raise ValueError("Conflicting SDK model names")
        reserved.add(name)
        source += "\n\n" + _model(name, schema, ts)
    if not ts:
        compile(source, "<generated>", "exec")
    return source + "\n"
