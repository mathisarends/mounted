"""Generate one OpenAPI document from the same contracts used by live requests."""

import inspect
from collections import defaultdict
from http import HTTPStatus

from pydantic import TypeAdapter

from . import CookieAuth
from .contract import REDIRECTS, Contract


def _close_objects(schema, definitions, seen):
    """Mirror extra='forbid' on structured inputs while allowing free-form maps."""
    if "$ref" in schema:
        key = schema["$ref"].split("/")[-1]
        if key in seen:
            return
        seen.add(key)
        schema = definitions[key]
    if "properties" in schema:
        schema["additionalProperties"] = False
        for field in schema["properties"].values():
            _close_objects(field, definitions, seen)
    if "items" in schema:
        _close_objects(schema["items"], definitions, seen)
    for choice in schema.get("anyOf", ()):
        _close_objects(choice, definitions, seen)


def _problems(errors):
    grouped = defaultdict(list)
    for error in errors:
        grouped[error.status].append(error)
    for status, variants in grouped.items():
        schemas = []
        for error in variants:
            problem = error.problem()
            schemas.append(
                {
                    "type": "object",
                    "properties": {
                        key: {"const": value, "type": "integer" if key == "status" else "string"}
                        for key, value in problem.items()
                    },
                    "required": list(problem),
                    "additionalProperties": False,
                }
            )
        yield (
            str(status),
            {
                "description": " / ".join(error.code for error in variants),
                "content": {
                    "application/problem+json": {
                        "schema": schemas[0] if len(schemas) == 1 else {"oneOf": schemas}
                    }
                },
            },
        )


def document(contracts: tuple[Contract, ...], *, title: str, version: str) -> dict:
    contracts = tuple(c for c in contracts if c.handler.recipe.include_in_schema)
    adapters = []
    for c in contracts:
        for item in c.inputs:
            if item.source == "file":
                continue
            adapters.append((item.codec, "validation", item.codec))
        adapters.append((c.output, "serialization", c.output))
    schemas, definitions = TypeAdapter.json_schemas(
        adapters, ref_template="#/components/schemas/{model}"
    )
    components = {"schemas": definitions.get("$defs", {})}
    paths = {}
    for c in contracts:
        route = c.handler.recipe
        try:
            success = {"description": HTTPStatus(route.status).phrase}
        except ValueError:
            success = {"description": "Success"}
        binary = {"type": "string", "format": "binary"}
        headers = (
            ("Location", *route.response_headers)
            if route.status in REDIRECTS
            else route.response_headers
        )
        if headers:
            success["headers"] = {name: {"schema": {"type": "string"}} for name in headers}
        if not c.empty:
            media = c.media_type
            schema = binary if c.binary else schemas[c.output, "serialization"]
            success["content"] = {media: route.media(schema)}
        responses = {str(route.status): success, **dict(_problems(c.errors))}
        operation = {"operationId": c.handler.name, "responses": responses}
        if route.tags:
            operation["tags"] = list(route.tags)
        operation["summary"] = (
            route.summary or c.handler.name.replace("_", " ").replace(".", " ").title()
        )
        if description := route.description or inspect.getdoc(c.handler.function):
            operation["description"] = description
        if isinstance(c.auth, CookieAuth):
            name = f"Cookie_{c.auth.name}"
            components.setdefault("securitySchemes", {})[name] = {
                "type": "apiKey",
                "in": "cookie",
                "name": c.auth.name,
            }
            operation["security"] = [{name: []}]
        elif c.auth:
            scheme = {"type": "http", "scheme": "bearer"}
            if c.auth.bearer_format:
                scheme["bearerFormat"] = c.auth.bearer_format
            name = "JWT" if c.auth.bearer_format == "JWT" else "Bearer"
            components.setdefault("securitySchemes", {})[name] = scheme
            operation["security"] = [{name: []}]
        if route.access.permissions:
            operation["x-permissions"] = list(route.access.permissions)
        if route.access.policies:
            operation["x-policies"] = [p.name for p in route.access.policies]
        for item in c.inputs:
            if item.source == "file":
                form = {
                    "type": "object",
                    "properties": {item.name: binary},
                    "additionalProperties": False,
                }
                if item.required:
                    form["required"] = [item.name]
                operation["requestBody"] = {
                    "required": item.required,
                    "content": {"multipart/form-data": {"schema": form}},
                }
                continue
            schema = dict(schemas[item.codec, "validation"])
            if not item.required:
                schema["default"] = item.codec.dump_python(item.parameter.default, mode="json")
            if item.source == "body":
                _close_objects(schema, components["schemas"], set())
                operation["requestBody"] = {
                    "required": item.required,
                    "content": {"application/json": {"schema": schema}},
                }
            else:
                operation.setdefault("parameters", []).append(
                    {
                        "name": item.name,
                        "in": item.source,
                        "required": item.required,
                        "schema": schema,
                    }
                )
        paths.setdefault(route.path, {})[route.method.lower()] = operation
    return {
        "openapi": "3.1.0",
        "info": {"title": title, "version": version},
        "paths": paths,
        "components": components,
    }
