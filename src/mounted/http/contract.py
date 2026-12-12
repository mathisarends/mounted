"""Preflight HTTP rules and share the resulting codecs with the OpenAPI exporter."""

import inspect
import re
from dataclasses import dataclass, fields, is_dataclass
from typing import Any

from pydantic import TypeAdapter

from ..declarations import Context
from ..graph import BuildError, Handler
from ..runtime import Runtime
from . import Bearer, Error, Route

INVALID = Error(None, 422, "invalid_input")
INTERNAL = Error(None, 500, "internal_error")
TEMPLATE = re.compile(r"{([a-zA-Z_]\w*)}")


@dataclass(frozen=True)
class Input:
    parameter: inspect.Parameter
    source: str
    codec: TypeAdapter

    @property
    def required(self):
        return self.parameter.default is inspect.Parameter.empty


@dataclass(frozen=True)
class Contract:
    handler: Handler
    inputs: tuple[Input, ...]
    auth: Bearer | None
    output: TypeAdapter
    errors: tuple[Error, ...]

    def render(self, value: Any) -> bytes:
        result = self.handler.signature.return_annotation
        if is_dataclass(result) and not isinstance(value, dict):
            value = {field.name: getattr(value, field.name) for field in fields(result)}
        validated = self.output.validate_python(value, from_attributes=True)
        return self.output.dump_json(validated, by_alias=True, warnings="error")


def _structured(schema: dict, definitions: dict | None = None) -> bool:
    if definitions is None:
        definitions = schema.get("$defs", {})
    if "$ref" in schema:
        return _structured(definitions[schema["$ref"].split("/")[-1]], definitions)
    return (
        schema.get("type") in ("array", "object")
        or "properties" in schema
        or any(_structured(option, definitions) for option in schema.get("anyOf", ()))
    )


def _inputs(handler: Handler, path: str) -> tuple[Input, ...]:
    names = TEMPLATE.findall(path)
    rest = TEMPLATE.sub("", path)
    if not path.startswith("/") or re.search(r"[{}?#]", rest) or len(set(names)) != len(names):
        raise handler.error("path", "Invalid path template", "Use unique /{name} placeholders")
    if set(names) - handler.signature.parameters.keys():
        raise handler.error(
            "path",
            "Unbound path placeholder",
            "Declare a typed public parameter for each placeholder",
        )
    inputs = []
    for param in handler.signature.parameters.values():
        codec = TypeAdapter(param.annotation)
        body = _structured(codec.json_schema())
        if param.name in names:
            if body or param.default is not param.empty:
                raise handler.error(
                    "path", f"Invalid path input {param.name}", "Use a required scalar"
                )
            source = "path"
        elif body:
            source = "body"
        else:
            source = "query"
        inputs.append(Input(param, source, codec))
    if sum(item.source == "body" for item in inputs) > 1:
        raise handler.error(
            "body", "Ambiguous JSON body", "Group fields into one structured argument"
        )
    return tuple(inputs)


def _auth(runtime: Runtime, handler: Handler) -> Bearer | None:
    contexts = [
        n.declaration for n in runtime.requirements[handler] if isinstance(n.declaration, Context)
    ]
    if not contexts:
        return None
    if len(contexts) != 1 or not isinstance(contexts[0], Bearer) or contexts[0].error.status != 401:
        raise handler.error(
            "auth", "Unsupported HTTP context", "Declare one http.bearer with a 401 error"
        )
    return contexts[0]


def compile_routes(runtime: Runtime) -> tuple[Contract, ...]:
    paths = {("GET", "/openapi.json")}
    codes, exceptions = {}, {}
    contracts = []
    for handler in runtime.plan.handlers_for(Route):
        route = handler.recipe
        key = (route.method, TEMPLATE.sub("{}", route.path))
        if key in paths:
            raise handler.error(
                "route", f"Conflicting {route.method} {route.path}", "Use a distinct method or path"
            )
        paths.add(key)
        auth = _auth(runtime, handler)
        errors = (*((auth.error,) if auth else ()), *route.raises, INVALID, INTERNAL)
        for error in errors:
            if not (400 <= error.status < 600 and re.fullmatch("[a-z][a-z0-9_]*", error.code)):
                raise handler.error(
                    "error", "Invalid public error", "Use a 4xx/5xx status and a snake_case code"
                )
            if codes.setdefault(error.code, error) != error or (
                error.exception and exceptions.setdefault(error.exception, error) != error
            ):
                raise handler.error(
                    "error",
                    f"Conflicting mapping for {error.code}",
                    "Use one mapping per exception and public code",
                )
        if handler.signature.return_annotation is inspect.Signature.empty:
            raise handler.error("result", "Missing response schema", "Annotate the return type")
        try:
            inputs = _inputs(handler, route.path)
            output = TypeAdapter(handler.signature.return_annotation)
            output.json_schema(mode="serialization")
        except BuildError:
            raise
        except (TypeError, ValueError) as exc:
            raise handler.error(
                "schema", "Invalid boundary type", "Use JSON-compatible annotations"
            ) from exc
        contracts.append(Contract(handler, inputs, auth, output, tuple(dict.fromkeys(errors))))
    return tuple(contracts)
