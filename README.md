# Mounted

A composable Python backend framework under development for Python 3.12+.
[SPEC.md](SPEC.md) describes the design and acceptance criteria.

## Development

Run `uv sync --locked`, then `uv run pytest`, `uv run ruff check` and
`uv run ruff format --check`.

## Composition

`build(plugins)` validates a set of declarations without opening resources.
Declare a concrete service with `Service(C)` or bind an interface with
`Service(Port, Implementation)`. Annotate constructor parameters and factory
inputs with service keys. Factories must declare their result type.

Plugin classes group `services` and child `plugins`. Declare a field with
`needs(T)` or an invocation parameter with `Inject[T]`. Services and plugins
default to application lifetime. A call-scoped consumer opts in with
`scope="call"`. Only invocation parameters can borrow a shorter-lived service.

Declare configuration as copyable data. Each build snapshots declarations.
Acquire live resources during activation. Keep mutable state on the activation
or on a service, never in class attributes.
