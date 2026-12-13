"""Preflight HTTP rules and share the resulting codecs with the OpenAPI exporter."""

import inspect
import re
from dataclasses import dataclass
from typing import Annotated, get_args, get_origin

from pydantic import TypeAdapter
from starlette.requests import Request

from ..boundary import validate_result
from ..declarations import Context
from ..graph import BuildError, Handler, is_stream
from ..runtime import Runtime
from . import (
    Bearer,
    Cookie,
    CookieAuth,
    Error,
    EventStream,
    Header,
    Query,
    Reply,
    Route,
    Stream,
    Upload,
)

INVALID = Error(None, 422, "invalid_input")
FORBIDDEN = Error(None, 403, "forbidden")
INTERNAL = Error(None, 500, "internal_error")
TEMPLATE = re.compile(r"{([a-zA-Z_]\w*)}")
REDIRECTS = {301, 302, 303, 307, 308}
EMPTY = REDIRECTS | {204, 205}


@dataclass(frozen=True)
class Input:
    parameter: inspect.Parameter
    source: str
    codec: TypeAdapter
    name: str
    repeated: bool = False

    @property
    def required(self):
        return self.parameter.default is inspect.Parameter.empty


@dataclass(frozen=True)
class Contract:
    handler: Handler
    inputs: tuple[Input, ...]
    auth: Bearer | CookieAuth | None
    request: bool
    result: type
    output: TypeAdapter
    errors: tuple[Error, ...]

    @property
    def empty(self):
        return self.handler.recipe.status in EMPTY or self.handler.recipe.method == "HEAD"

    @property
    def binary(self):
        return self.result in (bytes, Stream)

    @property
    def media_type(self):
        if self.handler.recipe.media_type:
            return self.handler.recipe.media_type
        if self.result is EventStream:
            return "text/event-stream"
        return "application/octet-stream" if self.binary else "application/json"

    def render(self, value):
        headers = {}
        if get_origin(self.handler.signature.return_annotation) is Reply:
            if not isinstance(value, Reply):
                raise TypeError("Expected http.Reply")
            headers, value = value.headers, value.body
        if self.result in (Stream, EventStream):
            if not isinstance(value, self.result) or not hasattr(value.chunks, "__aiter__"):
                raise TypeError("Expected an asynchronous byte stream")
            return value, headers
        validated = validate_result(self.output, self.result, value)
        if self.result is bytes:
            return validated, headers
        return self.output.dump_json(validated, by_alias=True, warnings="error"), headers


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


def compile_inputs(handler: Handler, path: str) -> tuple[Input, ...]:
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
    seen = set()
    for param in handler.signature.parameters.values():
        name = param.name
        markers = []
        if get_origin(param.annotation) is Annotated:
            markers = [
                m for m in get_args(param.annotation)[1:] if isinstance(m, Header | Cookie | Query)
            ]
        codec = TypeAdapter(param.annotation)
        schema = codec.json_schema()
        body = _structured(schema)
        repeated = len(markers) == 1 and isinstance(markers[0], Query)
        if repeated:
            if (
                name in names
                or schema.get("type") != "array"
                or _structured(schema.get("items", {}), schema.get("$defs", {}))
            ):
                raise handler.error(
                    "input", f"Invalid repeated query {name}", "Use a collection of scalar values"
                )
            source = "query"
        elif markers:
            if len(markers) != 1 or name in names or body:
                raise handler.error(
                    "input", f"Ambiguous input {name}", "Use a single scalar header or cookie"
                )
            marker = markers[0]
            source = "header" if isinstance(marker, Header) else "cookie"
            name = marker.name or (name.replace("_", "-") if source == "header" else name)
            if source == "header" and name.lower() in (
                "authorization",
                "accept",
                "content-type",
                "cookie",
            ):
                raise handler.error(
                    "input",
                    f"Reserved header {name}",
                    "Declare authentication or cookies separately",
                )
        elif param.name in names:
            if body or param.default is not param.empty:
                raise handler.error(
                    "path", f"Invalid path input {param.name}", "Use a required scalar"
                )
            source = "path"
        elif body:
            source = "file" if param.annotation is Upload else "body"
        else:
            source = "query"
        key = (source, name.lower() if source == "header" else name)
        if key in seen:
            raise handler.error("input", f"Duplicate {source} {name}", "Use distinct input names")
        seen.add(key)
        inputs.append(Input(param, source, codec, name, repeated))
    if sum(item.source in ("body", "file") for item in inputs) > 1:
        raise handler.error(
            "body", "Ambiguous JSON body", "Provide one structured argument or one file"
        )
    return tuple(inputs)


def authentication(
    runtime: Runtime, handler: Handler, connection: type
) -> Bearer | CookieAuth | None:
    """The one verifier a handler requires, next to its transport's connection object."""
    contexts = [
        n.declaration
        for n in runtime.requirements[handler]
        if isinstance(n.declaration, Context) and n.declaration.key is not connection
    ]
    if not contexts:
        return None
    if (
        len(contexts) != 1
        or not isinstance(contexts[0], Bearer | CookieAuth)
        or contexts[0].error.status != 401
    ):
        raise handler.error(
            "auth",
            "Unsupported context",
            "Declare one bearer or cookie verifier with a 401 error",
        )
    return contexts[0]


class Errors:
    """One mapping per exception and public code across the routes of a transport."""

    def __init__(self):
        self._codes, self._exceptions = {}, {}

    def check(self, handler: Handler, errors: tuple[Error, ...]) -> tuple[Error, ...]:
        for error in errors:
            if not (400 <= error.status < 600 and re.fullmatch("[a-z][a-z0-9_]*", error.code)):
                raise handler.error(
                    "error", "Invalid public error", "Use a 4xx/5xx status and a snake_case code"
                )
            if self._codes.setdefault(error.code, error) != error or (
                error.exception and self._exceptions.setdefault(error.exception, error) != error
            ):
                raise handler.error(
                    "error",
                    f"Conflicting mapping for {error.code}",
                    "Use one mapping per exception and public code",
                )
        return tuple(dict.fromkeys(errors))


def compile_routes(runtime: Runtime, *, docs: bool = True) -> tuple[Contract, ...]:
    paths = {("GET", "/openapi.json")}
    if docs:
        paths.update({("GET", "/docs"), ("GET", "/redoc"), ("GET", "/docs/oauth2-redirect")})
    declared, names = Errors(), set()
    contracts = []
    for handler in runtime.plan.handlers:
        route = handler.recipe
        if not isinstance(route, Route):
            continue
        # The graph only compares names within one recipe type. Operation IDs span all of them.
        if handler.name in names:
            raise handler.error(
                "name", f"Duplicate handler {handler.name}", "Give handlers unique names"
            )
        names.add(handler.name)
        if type(route.max_upload_bytes) is not int or route.max_upload_bytes <= 0:
            raise handler.error("upload", "Invalid upload limit", "Use a positive number of bytes")
        if route.method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            raise handler.error("method", "Unsupported HTTP method", "Use a supported REST method")
        if type(route.status) is not int or not (
            200 <= route.status < 300 or route.status in REDIRECTS
        ):
            raise handler.error("status", "Invalid success status", "Use a 2xx status or redirect")
        key = (route.method, TEMPLATE.sub("{}", route.path))
        if key in paths:
            raise handler.error(
                "route", f"Conflicting {route.method} {route.path}", "Use a distinct method or path"
            )
        paths.add(key)
        auth = authentication(runtime, handler, Request)
        route.access.validate(handler, auth.key if auth else None)
        request = any(
            isinstance(n.declaration, Context) and n.declaration.key is Request
            for n in runtime.requirements[handler]
        )
        errors = (
            *((auth.error,) if auth else ()),
            *((FORBIDDEN,) if route.access.needs else ()),
            *route.raises,
            INVALID,
            INTERNAL,
        )
        errors = declared.check(handler, errors)
        if handler.signature.return_annotation is inspect.Signature.empty:
            raise handler.error("result", "Missing response schema", "Annotate the return type")
        try:
            inputs = compile_inputs(handler, route.path)
            result = route.payload(handler.signature.return_annotation)
            if route.status in EMPTY and result is not type(None):
                raise handler.error(
                    "result", "This status has no body", "Annotate the result as None"
                )
            if (
                route.media_type is not None
                and not is_stream(handler)
                and (
                    result not in (bytes, Stream)
                    or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", route.media_type)
                )
            ):
                raise handler.error(
                    "result", "Invalid media type", "Set a media type only for bytes or streams"
                )
            if result in (Stream, EventStream) and route.method == "HEAD":
                raise handler.error("result", "HEAD cannot stream", "Return None")
            output = TypeAdapter(
                bytes if result is Stream else str if result is EventStream else result
            )
            output.json_schema(mode="serialization")
        except BuildError:
            raise
        except (TypeError, ValueError) as exc:
            raise handler.error(
                "schema", "Invalid boundary type", "Use JSON-compatible annotations"
            ) from exc
        contracts.append(Contract(handler, inputs, auth, request, result, output, errors))
    return tuple(contracts)
