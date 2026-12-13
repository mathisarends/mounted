"""Describe the frozen composition using names only. Never render values or defaults."""

from typing import get_args, get_origin

from .app import App
from .declarations import Context, Plugin
from .graph import Handler, Node, Plan


def _type_name(annotation):
    if origin := get_origin(annotation):
        args = ", ".join(_type_name(arg) for arg in get_args(annotation))
        return f"{getattr(origin, '__name__', 'type')}[{args}]"
    return getattr(annotation, "__name__", "value")


def _binding(node: Node) -> str:
    name = node.declaration.key.__name__
    if isinstance(node.declaration, Context):
        name += f" <- {node.owner}"
    elif node.factory is not node.declaration.key:
        name += f" <- {node.factory.__name__}"
    return f"{name} ({node.scope})"


def _services(plan: Plan, handler: Handler):
    seen = set()

    def describe(consumer, prefix):
        keys = dict.fromkeys(key for _, key in consumer.inputs)
        for key in keys:
            node = plan.providers[key]
            if isinstance(node.declaration, Context):
                continue
            if key in seen:
                yield f"{prefix}{key.__name__} (shared)"
                continue
            seen.add(key)
            yield prefix + _binding(node)
            yield from describe(node, prefix + "  ")

    yield from describe(handler, "")


def _describe(plan, handler, contract):
    recipe = handler.recipe
    if contract:
        yield f"{recipe.method} {recipe.path}    {handler.name}"
        inputs = [
            f"{item.parameter.name} {_type_name(item.parameter.annotation)} ({item.source})"
            for item in contract.inputs
        ]
    else:
        path = getattr(recipe, "path", "")
        yield f"{type(recipe).__name__} {path}".rstrip() + f"    {handler.name}"
        inputs = [
            f"{p.name} {_type_name(p.annotation)}" for p in handler.signature.parameters.values()
        ]
    yield f"owner      {handler.owner}"
    if inputs:
        yield "input      " + ", ".join(inputs)
    for node in plan.dependencies(handler):
        if isinstance(node.declaration, Context):
            yield "context    " + _binding(node)
    for index, line in enumerate(_services(plan, handler)):
        yield ("services   " if not index else "           ") + line
    if access := getattr(recipe, "access", None):
        if access.permissions:
            yield "requires   " + ", ".join(access.permissions)
        if access.policies:
            yield "policies   " + ", ".join(p.name for p in access.policies)
    yield "output     " + _type_name(handler.signature.return_annotation)
    errors = contract.errors if contract else getattr(recipe, "raises", ())
    if errors and all(hasattr(e, "status") for e in errors):
        yield "errors     " + ", ".join(
            f"{e.status} {e.code}" for e in sorted(errors, key=lambda e: e.status)
        )


def inspect_app(app: App, name: str | None = None) -> str:
    plan = app.build()
    contracts = {c.handler: c for c in app.transport("http").contracts}
    sections = []
    if not name:
        lines = []
        for node in plan.nodes:
            if isinstance(node.declaration, Plugin):
                lines.append(f"plugin     {node.owner} ({node.scope})")
            else:
                lines.append(f"binding    {_binding(node)}    owner {node.owner}")
        sections.append("\n".join(lines))
    for handler in plan.handlers:
        if name is None or name == handler.name:
            sections.append("\n".join(_describe(plan, handler, contracts.get(handler))))
    if not sections:
        raise LookupError("Unknown handler")
    return "\n\n".join(sections)
