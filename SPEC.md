# Mounted

**A composable Python framework for backends.**

**Status** · Design proposal, draft 0.1 · Python 3.12+

This document specifies the first implementation. All `mounted` imports, CLI
commands and diagnostic output are proposed interfaces. The examples describe
one application at different stages of growth.

Mounted is for teams that want to start with a small API and keep their
business code usable as more clients, protocols and integrations arrive.
The application selects plugins. Each plugin declares what it needs and
what it exposes. A developer can trace an incoming call to its business
rule without knowing how the container works.

| To answer this question | Start here |
| --- | --- |
| What does writing an app feel like? | [First route](#1-the-developer-experience) · [Task feature](#2-one-feature-from-rule-to-route) |
| What can a plugin depend on? | [Services and lifetimes](#3-the-public-model) |
| What does a client observe? | [HTTP contract](#4-http-and-contract-guarantees) |
| How does another protocol fit? | [Extensions and shared kernel](#5-extensions-and-framework-boundaries) |
| What should we build and test? | [Diagnostics](#6-inspection-and-diagnostics) · [Acceptance criteria](#7-implementation-order-and-acceptance) |

## 1. The developer experience

Start with a function and an ASGI application.

```python
from mounted import App

app = App()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
```

As the application grows, a team can move related handlers into a plugin,
give them typed dependencies and test the business rules directly in Python.
The function form and the plugin form produce the same route declarations.
Both go through the same checks, request handling and OpenAPI export.

**The design test** is whether a team can add a second way to complete a task
without editing the task, its use case or its existing HTTP handler. Removing
that second entry point must leave the HTTP contract intact.

### What the first version delivers

- An ASGI app with typed HTTP handlers, JSON responses, public errors and OpenAPI.
- Explicit plugin composition, typed services, scoped cleanup and startup checks.
- A public way to contribute a new kind of handler without changing the kernel.
- A way to inspect what will run and which plugin owns each declaration.

A conventional HTTP application must run without an agent, model credentials,
an agent SDK or a database. The first release targets a single Python process
per worker. Hosting workers, scheduling distributed jobs and implementing a
database engine are outside its scope.

## 2. One feature, from rule to route

A **feature** is a package that owns a business capability. Its entry point is
an ordinary plugin. The package can start with one file per responsibility
and split a file into a directory when needed.

```text
src/app/
  tasks/
    domain.py          Task, its rules and the repository contract
    application.py     TaskService and use cases
    infrastructure.py  Repository implementations
    presentation.py    Public data shapes and HTTP handlers
    plugin.py          Service bindings and presentation plugins
  identity/            Authentication and the public Actor contract
  main.py              Application composition
```

The following excerpts omit imports between application modules. The domain
and application blocks run together with only the Python standard library.

### Domain

A blocked task cannot be completed. Completing a finished task again succeeds
without changing it. The task owns both decisions.

```python
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol, Self
from uuid import UUID


class Status(StrEnum):
    OPEN = "open"
    BLOCKED = "blocked"
    DONE = "done"


class TaskBlocked(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Task:
    id: UUID
    owner_id: UUID
    status: Status

    def complete(self) -> Self:
        if self.status is Status.BLOCKED:
            raise TaskBlocked
        if self.status is Status.DONE:
            return self
        return replace(self, status=Status.DONE)


class TaskRepository(Protocol):
    async def find(self, task_id: UUID, *, owner_id: UUID) -> Task | None:
        """Return the owner's task or None if it is absent or invisible."""

    async def save(self, task: Task) -> None:
        """Persist the task within the current unit of work."""
```

### Application

The use case limits the lookup to the authenticated owner. An unknown ID and
another owner's ID produce the same failure. The same rule applies to every
caller, including a future RPC method or agent tool.

```python
class TaskMissing(Exception):
    pass


class TaskService:
    def __init__(self, repository: TaskRepository) -> None:
        self._repository = repository

    async def get(self, task_id: UUID, *, owner_id: UUID) -> Task:
        task = await self._repository.find(task_id, owner_id=owner_id)
        if task is None:
            raise TaskMissing
        return task

    async def complete(self, task_id: UUID, *, owner_id: UUID) -> Task:
        task = await self.get(task_id, owner_id=owner_id)
        completed = task.complete()
        if completed != task:
            await self._repository.save(completed)
        return completed
```

### Presentation

The application supplies an `Actor` with a verified `user_id`. The client
supplies only `task_id`. A separate response type keeps ownership data private.

```python
from mounted import Inject, Plugin, http, needs


@dataclass(frozen=True, slots=True)
class TaskView:
    id: UUID
    status: Status


missing = http.error(TaskMissing, status=404, code="task_missing")
blocked = http.error(TaskBlocked, status=409, code="task_blocked")


class TasksHTTP(Plugin, scope="call"):
    service = needs(TaskService)

    @http.get("/tasks/{task_id}", name="tasks.get", raises=[missing])
    async def get(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.get(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)

    @http.post(
        "/tasks/{task_id}/completion",
        name="tasks.complete",
        raises=[missing, blocked],
    )
    async def complete(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.complete(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)
```

The decorator says exactly which interface the developer publishes. There is
no public `@operation` step. A plain method stays private to the application.
The `http` qualifier also allows a method named `get` and another `@http.get`
declaration in the same class.

### Infrastructure and composition

The application chooses the repository. `MemoryTasks` is an application-owned
store implementing `TaskRepository`. The example's `Authentication` plugin
provides an actor per call. Its verifier takes the bearer token from the
request and returns a trusted actor or raises a declared authentication
error. The HTTP adapter adds that security scheme and 401 response to every
handler requiring this actor. The health endpoint stays public.

```python
from mounted import App, Plugin, Service


class Tasks(Plugin):
    services = (Service(TaskService, scope="call"),)
    plugins = (TasksHTTP(),)


app = App(
    plugins=[
        Authentication(),
        Service(TaskRepository, MemoryTasks, scope="app"),
        Tasks(),
    ],
)
```

For SQL, a persistence plugin would own a connection pool for the application
and provide a repository per call. The same `TaskService` works with either
binding. A test builds a fresh app with its own store. Two apps in the same
process must never share a mutable registry.

### Where DDD fits

A bounded context owns its vocabulary and business rules. It can contain
several features. Other contexts use its published contracts. Repositories,
tables and internal domain classes stay local to their owner.

Domain and application code use ordinary Python and constructor injection.
Infrastructure implements the ports. Presentation translates public inputs
and outputs. Composition is the only place that selects implementations.
Mounted requires no entity superclass, repository superclass or directory
layout. A health check needs none of these layers.

## 3. The public model

**Everything that adds a capability uses the plugin mechanism.** The kernel
owns composition, service lookup, activation and cleanup. The HTTP integration,
an application feature and a third-party transport all use the same public
extension points.

| Name | Contract |
| --- | --- |
| `App` | Compose a list of declarations into an ASGI application. Own the running application scope. |
| `Plugin` | Declare services, nested plugins, handlers and lifecycle work. A declaration can be reused across apps. |
| `Service(T, C)` | Bind the service key `T` to an implementation constructed from `C`. `Service(C)` binds the concrete class to itself. |
| `needs(T)` | Bind a typed field once for the lifetime of a plugin activation. |
| `Inject[T]` | Resolve a parameter from the current invocation. Exclude it from every client input schema. |
| `hook(Event)` | Observe a named lifecycle event in the owning scope. |

`http` is a namespace supplied by the default HTTP plugin. `App()` includes
that plugin once. `@app.get` and `@http.get` differ only in who owns the
declaration. The former attaches to an app, the latter to a plugin class.

### Dependency resolution

- A service key is the declared Python type. The implementation can be a
  class or a typed factory, including an async factory. Resolve its inputs
  by annotation. A factory must declare its result type. Protocol keys
  require an explicit binding. Mounted never scans installed packages.
- `Service(T, C)` and `Plugin` default to `scope="app"`. A call-scoped class
  opts in with `scope="call"`. Application plugins can declare call-scoped
  children without holding a reference to a live child.
- Exactly one provider must satisfy a required key at each use site. Missing
  providers, conflicting bindings, dependency cycles and invalid lifetimes
  fail before the first request. Reordering siblings cannot repair a conflict.
- A plugin's `services` and `plugins` tuples describe contributions to the app.
  Grouping records ownership for diagnostics and cleanup. It grants no access
  to another plugin's private state.
- Decorators and constructors collect declarations until the first explicit
  build or ASGI startup. Freeze the graph at that point. A second build of
  the same app reuses its plan. Late declarations fail with their location.

### Build once, activate within a scope

| Owner | Created | Released | Examples |
| --- | --- | --- | --- |
| App | ASGI startup | After active work stops | Connection pool, task store |
| Connection, when a transport needs it | Accepted connection | Disconnect or shutdown | WebSocket identity and subscriptions |
| Call | Each request, RPC invocation or tool call | Completion, error or cancellation | Actor, unit of work, repository, handler |

A call inherits from its connection if one exists, otherwise from the app.
Only the app and call scopes are required for the first HTTP implementation.
Each binding has at most one live instance per owning scope. A longer-lived
object cannot retain a shorter-lived dependency through its constructor or
`needs()`. An app-scoped method can receive a call-scoped `Inject[T]` parameter.

For `TasksHTTP`, build records the unbound methods. Each request creates a
fresh handler activation, binds `service`, then calls the method. No request
writes a user, transaction or bound service onto a shared plugin declaration.
A handler activation never adds a new route.

### Lifecycle and failures

1. **Build.** Expand nested plugins, collect declarations, validate dependencies
   and compile a fixed route table. Constructors only describe configuration.
   Building and inspecting the app must work with the database offline.
2. **Start.** Activate providers before consumers. Resolve ties in declaration
   order. An activation can acquire resources in `setup(scope)` and register
   cleanup immediately. Failed startup unwinds acquired resources in reverse
   order, including partial setup. The app stays unavailable.
3. **Invoke.** Open a call scope, resolve identity, validate public input,
   bind services and call the handler. Validate and serialize a finite result
   before committing a participating unit of work. Send success only after
   commit succeeds. Failures before commit trigger rollback and cleanup.
4. **Stop.** Refuse new calls, drain active work up to the configured deadline,
   cancel remaining work and close child scopes before their parents. Cleanup
   runs once even when cancellation races with shutdown. A failed cleanup
   must not prevent the remaining resources from closing.

A disconnect after commit cannot undo a write. Operations that need safe
retries define their own idempotency rules. The task example guarantees
sequential retries. Concurrent writes require an atomic guard in the
repository. Long streams acquire short-lived units of work for individual
reads or writes.

Hooks run in declaration order within the scope that owns their registration.
Observers receive immutable event data. They cannot change a result or grant
access. Report observer failures separately, without retrying a committed
operation. Authorization and transaction handling belong to the invocation
path and must propagate failures.

## 4. HTTP and contract guarantees

The default adapter uses FastAPI for HTTP and Pydantic for boundary validation.
The app exposes ASGI. Only the adapter imports FastAPI. Mounted owns the
declarations, their identities and the service graph. Each request uses one
dependency graph and one owner for each resource.

| Input or output | Rule for the first implementation |
| --- | --- |
| Path | Every placeholder must match a typed public parameter. |
| Query | Remaining scalar parameters use their declared types and defaults. |
| Body | At most one structured JSON argument. Reject ambiguous bodies during build. Unexpected body fields fail validation. |
| Context | `Inject[T]` always comes from a provider. Input cannot override it. |
| Result | The return annotation determines the public schema. Serialize only declared fields. |
| Failure | Declared exceptions map to stable public codes. Unexpected failures return a generic 500 response. |

Bind paths and match the HTTP method before invoking a handler. Unmatched
paths and unsupported methods produce 404 and 405 respectively. A matched
handler that declares no body rejects a nonempty JSON body with 422. It
never binds input to an injected parameter.

An explicit `name` is the OpenAPI operation ID. Otherwise use the Python
function name. Duplicate IDs and conflicting method/path templates fail build,
including paths that differ only by placeholder name. A rename keeps its
public identity when the explicit name stays fixed.

### Observable behavior of `tasks.complete`

`POST /tasks/{task_id}/completion` requires a verified actor and a UUID path
parameter. It accepts no owner field. OpenAPI describes the authentication
scheme, the public response and every status listed below.

| Condition | HTTP | Public result |
| --- | --- | --- |
| Open task owned by caller | 200 | Task ID and `"done"` status |
| Already complete | 200 | Same response, no second write |
| Missing or invalid credentials | 401 | `login_required` |
| Unknown task or another owner's task | 404 | Identical `task_missing` problem |
| Blocked task | 409 | `task_blocked`, no write |
| Authenticated caller, malformed UUID or unexpected body | 422 | `invalid_input` |
| Unexpected exception or commit failure | 500 | `internal_error` |

HTTP errors use `application/problem+json`. A blocked task produces the
following public body. Exception text, credentials and database details stay
out of the response.

```json
{
  "type": "urn:mounted:problem:task_blocked",
  "title": "Task blocked",
  "status": 409,
  "code": "task_blocked"
}
```

The example derives the default title from the public code. The authentication
provider contributes the 401 contract. The HTTP plugin contributes validation
and unexpected-failure contracts. Incompatible mappings for the same exception
or public code fail build. A declared error escapes the unit of work before
the adapter renders it.

## 5. Extensions and framework boundaries

### How a new decorator works

An extension author provides a decorator and a plugin that consumes its
declarations. The same mechanism must support built-in HTTP routes and a
test-only transport written outside the Mounted source tree.

1. The decorator attaches immutable metadata to a function through
   `registration(recipe)`. It preserves the original callable and signature.
2. During build, the owning integration reads the recipe, declares required
   services and contributes a named handler to its registry. An absent
   integration is a build error naming the offending method.
3. At invocation, the integration supplies trusted context and validated
   arguments. The runtime binds the handler to the correct activation.
4. The integration owns every subscription and releases it on shutdown.
   Registration during a request and live changes to the route table are
   outside the first version.

An extension must be able to do this through documented interfaces. A
transport-specific branch in the kernel fails this design test.

### One use case, independently published interfaces

Each entry point chooses its own input, authentication and response shape.
Adding a protocol to the app never publishes existing methods automatically.
Permission to read a task over HTTP grants no implicit MCP tool access.

| Interface | Explicit declaration | Identity source | Delivery |
| --- | --- | --- | --- |
| HTTP | `@http.get(...)` | Request credentials | First implementation |
| WebSocket RPC | `@rpc.method("tasks.get")` | Connection identity checked for each call | Next transport |
| SSE | `@sse.stream("/tasks/events")` | Request credentials rechecked while open | Optional plugin |
| Raw WebSocket | `@ws.route("/tasks/{id}/audio")` | Handshake origin and credentials, the latter rechecked while open | Optional plugin |
| MCP | `@mcp.tool("get_task")` | Tool caller's authorized identity | Later |
| Harnessed | `@tool` on an agent plugin | Agent session's delegated authority | Optional integration |

For example, the following future RPC plugin can be added alongside
`TasksHTTP` when the app explicitly enables an RPC endpoint.

```python
from mounted.rpc import rpc


class TasksRPC(Plugin, scope="call"):
    service = needs(TaskService)

    @rpc.method("tasks.get")
    async def get(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.get(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)
```

RPC calls on one connection each get their own transaction and call scope.
A stream must define cancellation and terminal errors once headers have been
sent. Domain events record business facts. A feature explicitly maps them
to public messages. Lifecycle hooks observe runtime activity and provide
no durable delivery guarantee.

### The shared kernel

Mounted owns backend behavior. Harnessed owns agents, tools and conversations.
The candidate shared kernel, provisionally called **Cordify**, owns scopes,
typed service bindings, plugin activation, hooks and reversible registrations.
A common kernel must work with the Python standard library alone.

The first prototype should exercise the existing Harnessed kernel through
a small integration boundary. Importing `harnessed.kernel` currently initializes
the agent package. Before distributing Mounted independently, demonstrate a
neutral import path and shared lifecycle tests. A separately published kernel
remains an open packaging decision.

An optional integration can share an application-owned pool or store between
an HTTP handler and an agent tool. Each side opens its own invocation scope
and supplies its own identity. A model turn must never keep an HTTP transaction
alive.

## 6. Inspection and diagnostics

A developer should be able to answer “What will handle this request, and
where does its state come from?” without starting a server.

```console
$ mounted inspect app.main:app tasks.complete
POST /tasks/{task_id}/completion    tasks.complete
owner      Tasks > TasksHTTP.complete
input      task_id UUID (path)
context    Actor <- Authentication (call)
services   TaskService (call) -> TaskRepository <- MemoryTasks (app)
output     TaskView
errors     401 login_required, 404 task_missing, 409 task_blocked,
           422 invalid_input, 500 internal_error
```

- `mounted dev app.main:app` runs the ASGI app locally.
- `mounted check app.main:app` builds and validates the graph and HTTP
  contracts without entering lifespans. It imports the application module.
- `mounted inspect app.main:app [name]` prints the whole composition or a
  single handler. Never print object representations or secret values.
- `mounted export app.main:app` writes deterministic OpenAPI JSON to stdout.
  The live server must expose the same contract.

Commands exit with 0 on success, 1 for a failed application check and 2 for
invalid command usage. Diagnostics go to stderr so a failed export cannot
masquerade as a valid document.

A build diagnostic includes its code, the declaration location, the owning
plugin and a repair. For a missing repository the useful path is
`TasksHTTP.complete → TaskService → TaskRepository`. For a lifetime error,
name both scopes and the field that retains the invalid reference.

**Source analysis is a separate guarantee.** The Canon prototype produced
valid runtime contracts while its source checker reported `CAN003` for a
parameterized route factory. Keep declarations at their source locations.
A future static checker must distinguish proven errors, verified declarations
and incomplete analysis. Successful app construction alone cannot establish
that every exception path is declared.

## 7. Implementation order and acceptance

### M1 · A usable HTTP application

Deliver the health route and the two task routes, the service graph, scope
cleanup, OpenAPI and the four CLI commands. Use an in-memory repository and
two distinct test identities. Require the following observable results.

| Check | Passing result |
| --- | --- |
| Domain isolation | The domain and use cases run without site packages. Completion, repeat completion and blocked tasks behave as specified. |
| HTTP parity | A function route and an equivalent plugin route produce identical public schemas and results. |
| Access control | A forged owner field never changes identity. Missing and foreign tasks are indistinguishable. |
| Concurrent calls | Two simultaneous callers never see each other's actor, handler state or unit of work. |
| Preflight | Missing services, cycles, duplicate bindings, invalid lifetimes and duplicate routes fail before any resource opens. |
| Rollback | A failed startup closes acquired resources once in reverse order. A failed response validation rolls back. A failed commit never sends success. |
| Cancellation | Cancelling an active call releases its resources. The app remains usable for a later request. |
| Contract | The documented error matrix matches live responses. Export twice from fresh apps and compare the resulting JSON. |
| Reuse | Two apps built from the same plugin declarations can run concurrently with different stores. Closing one leaves the other working. |
| Extensibility | An external test plugin registers, invokes and releases a handler through the public extension API alone. |

### M2 · Prove the abstraction with a second transport

Expose `tasks.get` and `tasks.complete` over authenticated WebSocket RPC.
Complete one task over HTTP and read it over RPC. Complete a second task
over RPC and read it over HTTP. Verify caller isolation, distinct per-call
resources, error translation and an unchanged HTTP contract when RPC is
removed. Keep the domain, application and HTTP plugin unchanged.

### Later decisions

Evaluate SSE, MCP, generated Python and TypeScript clients, persistent
database integrations and a Harnessed bridge independently. Revisit kernel
packaging after both runtimes pass the same ownership tests. Add a new
public primitive only when a concrete use case cannot be expressed with
the existing ones.
