"""Compile immutable, application-local execution plans without entering any scope."""

import inspect
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import get_args, get_origin, get_type_hints

from .declarations import Context, Inject, Lifetime, Plugin, Service, _Field


class BuildError(ValueError):
    def __init__(self, code: str, owner: str, source, message: str, repair: str):
        try:
            file = inspect.getsourcefile(source)
            line = inspect.getsourcelines(source)[1]
            location = f"{file}:{line}"
        except (OSError, TypeError):
            location = getattr(source, "__module__", "<application>")
        self.code, self.owner, self.location, self.repair = code, owner, location, repair
        super().__init__(f"{code} {location} [{owner}] {message}. {repair}")


@dataclass(frozen=True, eq=False)
class Node:
    declaration: Plugin | Service | Context
    owner: str
    scope: Lifetime
    inputs: tuple[tuple[str, type], ...]
    factory: Callable | None = None

    @property
    def source(self):
        return self.factory or type(self.declaration)


@dataclass(frozen=True, eq=False)
class Handler:
    recipe: object
    plugin: Node | None
    function: Callable
    signature: inspect.Signature
    injected: tuple[tuple[str, type], ...]

    @property
    def owner(self) -> str:
        prefix = self.plugin.owner if self.plugin else "App"
        return f"{prefix}.{self.function.__name__}"

    @property
    def name(self) -> str:
        return getattr(self.recipe, "name", None) or self.function.__name__

    @property
    def inputs(self) -> tuple[tuple[str, type], ...]:
        fields = self.plugin.inputs if self.plugin else ()
        required = tuple(("", key) for key in getattr(self.recipe, "needs", ()))
        return (*fields, *self.injected, *required)

    def error(self, code: str, message: str, repair: str) -> BuildError:
        return BuildError(code, self.owner, self.function, message, repair)


@dataclass(frozen=True)
class Plan:
    nodes: tuple[Node, ...]
    providers: Mapping[type, Node]
    handlers: tuple[Handler, ...]
    plugins: tuple[Node, ...]

    def handlers_for(self, recipe: type) -> tuple[Handler, ...]:
        return tuple(h for h in self.handlers if type(h.recipe) is recipe)

    def dependencies(self, handler: Handler) -> tuple[Node, ...]:
        """Reachable bindings in provider-first order, including transitive context."""
        required = set()

        def visit(consumer):
            for _, key in consumer.inputs:
                node = self.providers[key]
                if node not in required:
                    required.add(node)
                    visit(node)

        visit(handler)
        return tuple(node for node in self.nodes if node in required)


def is_stream(handler: Handler) -> bool:
    """Whether the call stays open while it delivers events or messages."""
    return getattr(handler.recipe, "stream", False)


def _signature(function, owner: str, *, method: bool = False) -> inspect.Signature:
    try:
        hints = get_type_hints(function, include_extras=True)
        signature = inspect.signature(function)
    except (NameError, TypeError, ValueError) as exc:
        raise BuildError(
            "signature",
            owner,
            function,
            "Unresolved annotation",
            "Use importable types and a typed signature",
        ) from exc
    params = list(signature.parameters.values())
    if method:
        if not params:
            raise BuildError("signature", owner, function, "Missing receiver", "Add self")
        params = params[1:]
    typed = []
    for param in params:
        if (
            param.kind not in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
            or param.name not in hints
        ):
            raise BuildError(
                "signature",
                owner,
                function,
                f"Invalid parameter {param.name}",
                "Use typed, keyword-addressable parameters",
            )
        typed.append(param.replace(annotation=hints[param.name]))
    return signature.replace(
        parameters=typed, return_annotation=hints.get("return", signature.empty)
    )


def _provider(declaration: Service | Context, owner: str) -> Node:
    key = declaration.key
    if not isinstance(key, type):
        raise BuildError(
            "key", owner, type(declaration), "Invalid service key", "Use a Python type"
        )
    if isinstance(declaration, Context):
        return Node(declaration, owner, "call", ())
    factory = declaration.factory if declaration.factory is not None else key
    if inspect.isclass(factory):
        if getattr(factory, "_is_protocol", False) or inspect.isabstract(factory):
            raise BuildError(
                "abstract",
                owner,
                factory,
                f"{key.__name__} needs an implementation",
                "Bind a concrete class or typed factory",
            )
        signature = (
            inspect.Signature()
            if factory.__init__ is object.__init__
            else _signature(factory.__init__, owner, method=True)
        )
    else:
        signature = _signature(factory, owner)
        if signature.return_annotation in (signature.empty, None, type(None)):
            raise BuildError(
                "factory",
                owner,
                factory,
                f"Missing result type for {key.__name__}",
                "Annotate the factory result",
            )
    inputs = tuple((p.name, p.annotation) for p in signature.parameters.values())
    return Node(declaration, owner, declaration.scope, inputs, factory)


def _handler(recipe, node: Node | None, function) -> Handler:
    owner = f"{node.owner if node else 'App'}.{function.__name__}"
    signature = _signature(function, owner, method=node is not None)
    public, injected = [], []
    for p in signature.parameters.values():
        if get_origin(p.annotation) is Inject:
            injected.append((p.name, get_args(p.annotation)[0]))
        else:
            public.append(p)
    return Handler(recipe, node, function, signature.replace(parameters=public), tuple(injected))


def members(plugin: Plugin) -> dict[str, object]:
    return {
        name: value for base in reversed(type(plugin).__mro__) for name, value in vars(base).items()
    }


def build(
    plugins: Iterable[Plugin | Service | Context] = (),
    functions: Iterable[tuple[object, Callable]] = (),
) -> Plan:
    nodes: list[Node] = []
    providers: dict[type, Node] = {}
    consumers: dict[type, Node] = {}
    handlers = [_handler(recipe, None, fn) for recipe, fn in functions]

    def collect(item, parents: tuple[Plugin, ...] = ()):
        path = " > ".join(type(p).__name__ for p in parents)
        if isinstance(item, Service | Context):
            node = _provider(item, path or "App")
            if item.key in providers:
                other = providers[item.key]
                raise BuildError(
                    "duplicate",
                    node.owner,
                    node.source,
                    f"{item.key.__name__} also bound by {other.owner}",
                    "Keep exactly one binding",
                )
            providers[item.key] = node
            nodes.append(node)
            return
        if not isinstance(item, Plugin):
            raise BuildError(
                "plugin",
                path or "App",
                type(item),
                "Invalid declaration",
                "Supply a plugin instance, service or context",
            )
        owner = f"{path} > {type(item).__name__}" if path else type(item).__name__
        if any(parent is item for parent in parents):
            raise BuildError(
                "cycle", owner, type(item), "Recursive plugin tree", "Remove the cycle"
            )
        fields = members(item)
        inputs = tuple((name, v.key) for name, v in fields.items() if isinstance(v, _Field))
        node = Node(item, owner, item.scope, inputs)
        nodes.append(node)
        if item.accepts is not None:
            if item.accepts in consumers or item.scope != "app":
                raise BuildError(
                    "integration",
                    owner,
                    type(item),
                    "Invalid recipe ownership",
                    "Install exactly one app-scoped integration per recipe",
                )
            consumers[item.accepts] = node
        for function in fields.values():
            for recipe in getattr(function, "__mounted__", ()):
                handlers.append(_handler(recipe, node, function))
        for child in (*item.services, *item.plugins):
            collect(child, (*parents, item))

    for declaration in plugins:
        collect(deepcopy(declaration))

    names = set()
    for handler in handlers:
        kind = type(handler.recipe)
        if kind not in consumers:
            raise handler.error(
                "integration",
                f"No integration for {kind.__name__}",
                "Install the plugin that accepts this recipe",
            )
        if (kind, handler.name) in names:
            raise handler.error(
                "name", f"Duplicate handler {handler.name}", "Give handlers unique names"
            )
        names.add((kind, handler.name))

    order = _validate(nodes, providers, handlers)
    declared = tuple(node for node in nodes if isinstance(node.declaration, Plugin))
    plan = Plan(order, MappingProxyType(providers), tuple(handlers), declared)
    for node in declared:
        if validate := getattr(node.declaration, "validate_plan", None):
            validate(plan)
    return plan


def _validate(
    nodes: list[Node], providers: dict[type, Node], handlers: list[Handler]
) -> tuple[Node, ...]:
    # Start at published handlers so a transitive failure includes the whole path.
    checked = set()

    def visit(consumer, path, stack):
        if consumer in checked:
            return
        source = consumer.function if isinstance(consumer, Handler) else consumer.source
        scope = "call" if isinstance(consumer, Handler) else consumer.scope
        if scope not in ("app", "call"):
            raise BuildError("scope", consumer.owner, source, "Invalid scope", "Use app or call")
        for field, key in consumer.inputs:
            if not isinstance(key, type):
                raise BuildError(
                    "key", consumer.owner, source, f"Invalid key at {field}", "Use a service type"
                )
            target = providers.get(key)
            trace = f"{path} -> {key.__name__}"
            if target is None:
                raise BuildError(
                    "missing", consumer.owner, source, trace, f"Bind Service({key.__name__}, ...)"
                )
            if target in stack:
                raise BuildError(
                    "cycle", consumer.owner, source, trace, "Break the dependency cycle"
                )
            if scope == "app" and target.scope == "call":
                raise BuildError(
                    "lifetime",
                    consumer.owner,
                    source,
                    f"{path}.{field} (app) retains {key.__name__} (call)",
                    "Use a call-scoped consumer or an Inject parameter",
                )
            visit(target, trace, (*stack, target))
        checked.add(consumer)

    for handler in handlers:
        visit(handler, handler.owner, ())
    for node in nodes:
        label = (
            node.owner if isinstance(node.declaration, Plugin) else node.declaration.key.__name__
        )
        visit(node, label, (node,))

    # Pick the earliest ready declaration each time, even when a new one just became ready.
    pending = {node: {providers[key] for _, key in node.inputs} for node in nodes}
    order = []
    while pending:
        ready = next(node for node, requirements in pending.items() if not requirements)
        order.append(ready)
        del pending[ready]
        for requirements in pending.values():
            requirements.discard(ready)
    return tuple(order)
