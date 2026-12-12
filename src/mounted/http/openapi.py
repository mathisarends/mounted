"""Generate one OpenAPI document from the same contracts used by live requests."""

from collections import defaultdict

from pydantic import TypeAdapter

from .contract import Contract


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


def document(contracts: tuple[Contract, ...]) -> dict:
    adapters = []
    for c in contracts:
        for item in c.inputs:
            adapters.append((item.codec, "validation", item.codec))
        adapters.append((c.output, "serialization", c.output))
    schemas, definitions = TypeAdapter.json_schemas(
        adapters, ref_template="#/components/schemas/{model}"
    )
    components = {"schemas": definitions.get("$defs", {})}
    paths = {}
    for c in contracts:
        route = c.handler.recipe
        responses = {
            "200": {
                "description": "Success",
                "content": {"application/json": {"schema": schemas[c.output, "serialization"]}},
            },
            **dict(_problems(c.errors)),
        }
        operation = {"operationId": c.handler.name, "responses": responses}
        if c.auth:
            components["securitySchemes"] = {"Bearer": {"type": "http", "scheme": "bearer"}}
            operation["security"] = [{"Bearer": []}]
        for item in c.inputs:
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
                        "name": item.parameter.name,
                        "in": item.source,
                        "required": item.required,
                        "schema": schema,
                    }
                )
        paths.setdefault(route.path, {})[route.method.lower()] = operation
    return {
        "openapi": "3.1.0",
        "info": {"title": "Mounted", "version": "0.1.0"},
        "paths": paths,
        "components": components,
    }
