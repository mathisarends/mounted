# Mounted

A composable Python backend framework under development for Python 3.12+.
[SPEC.md](SPEC.md) describes the design and acceptance criteria.
The [application guide](GUIDE.md) covers configuration and runtime integrations.

## Try the whole flow

From a checkout, run `uv run --locked python -m examples.notes.demo`.
The [walkthrough](examples/notes/demo.py) migrates a temporary SQLite database,
generates a Python client, creates a note, receives its WebSocket event and
checks the asynchronous activity count. An MCP client and a Harnessed agent
read the same note with a separate delegated token. The model is scripted.
No external database, model credentials or running server are needed.

For a live PostgreSQL run with the TypeScript client, see the
[local Docker walkthrough](GUIDE.md#local-deployment-and-limits).

## First route

```python
from mounted import App

app = App()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
```

Use an ASGI server with lifespan enabled. `app.build()` validates and freezes
declarations without starting the app. `app.openapi()` and `GET /openapi.json`
return the same contract. With a transport-only async test client, wrap the
test in `async with app.runtime` to run startup and shutdown.

Use `@http.get` and `@http.post` on plugin methods. Path placeholders are
required scalar arguments. Other scalars come from the query string and one
structured argument can consume a JSON body. The return annotation determines
the public response. List exception mappings in `raises` with
`http.error(ExceptionType, status=409, code="task_blocked")`.

Declare `http.bearer(Actor, verify, error=login_required)` in a plugin's
`services` to supply a trusted identity to handlers requiring `Inject[Actor]`.
The verifier receives the token and either returns an actor or raises the
declared 401 exception. Other handlers remain public.

## REST and middleware

Both `app` and `http` expose GET, POST, PUT, PATCH, DELETE, HEAD and OPTIONS
decorators. GET also handles HEAD unless overridden. OPTIONS advertises
allowed methods unless handled explicitly. Use `status=201` for creation
and `status=204` with a `None` result for deletion.

```python
from typing import Annotated
from mounted import App, http
from starlette.middleware.cors import CORSMiddleware

app = App(title="Notes", version="1.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["https://client.example"], allow_methods=["GET", "POST"]
)


@app.post("/notes", status=201, tags=["Notes"], summary="Create a note")
def create(
    note: dict[str, str],
    revision: Annotated[int, http.Header("X-Revision")],
    lang: Annotated[str, http.Cookie("language")] = "en",
) -> http.Reply[dict[str, str]]:
    return http.Reply(note, {"Location": f"/notes/{revision}"})
```

ASGI middleware wraps HTTP in registration order, outermost first.
Alternatively pass `middleware=[http.middleware(MyMiddleware, ...)]` to
`App`. Swagger UI at `/docs` and ReDoc at `/redoc` use the exported document
and load their UI assets from a CDN. Set `docs=False` to disable both UIs.

Use one `http.Upload` parameter for a multipart file named after the parameter
(8 MiB by default, buffered). Set `max_upload_bytes` on a route to change the limit. Configure ingress limits for the whole request.
Return `bytes` for binary content or `http.Stream(chunks)` for an async
iterable of bytes. Streaming begins **after** the call closes. The iterator
must own any resources it needs. A stream failure cannot roll back a commit
or change the status after the headers have been sent.

### Browser sessions and files

Use `http.cookie_auth(Actor, "session", verify, error=login_required)` in place
of a bearer declaration for a browser session. The verifier takes the cookie
value and returns an actor or raises the declared exception. Verification
precedes input binding. The same cookie name is published in OpenAPI. Keep
the application's CSRF and WebSocket origin checks in place.

Return `http.Reply(None, {"Location": url}, cookies=(cookie_a, cookie_b))`
from a route declared with `status=307` and return type `http.Reply[None]`.
Each cookie string becomes a separate Set-Cookie field. A redirect needs a
Location. OAuth callbacks can opt out of the public schema with
`include_in_schema=False` and allow extra provider parameters with
`strict_query=False`. Register `Context(Request)` and inject `Inject[Request]`
for direct access to a Starlette request.

```python
@app.get("/deck", media_type="application/pdf", response_headers=["Content-Disposition"])
async def deck(pages: Annotated[list[int], http.Query()]) -> http.Reply[bytes]:
    return http.Reply(await render_pages(pages), {"Content-Disposition": "attachment"})
```

Here `pages=1&pages=2` binds two integers. The generated SDKs encode repeated
parameters and return binary content as bytes or ArrayBuffer. They omit
redirect-only routes, which clients open through browser navigation.

## Run the tasks example

From the repository root, use Python 3.12+ and uv.

```sh
uv sync --locked
uv run mounted check examples.app.main:app
uv run mounted inspect examples.app.main:app tasks.complete
uv run mounted export examples.app.main:app
uv run mounted dev examples.app.main:app
```

In another terminal, try a public route and an authenticated write.

```sh
curl http://127.0.0.1:8000/health
curl -X POST -H "Authorization: Bearer demo-alice" http://127.0.0.1:8000/tasks/00000000-0000-0000-0000-000000000001/completion
```

The demo has public test tokens. Use it locally only. Alice owns the first
task and the blocked second task. Bob (`demo-bob`) owns the third. The
[composition root](examples/app/main.py) creates a fresh store at startup
and binds a repository per call so writes can be staged until commit.
Sequential retries are idempotent. Concurrent writers would need a repository
with atomic updates.

The offline commands import your module and build the app without starting
resources. Omit the handler name to inspect all registrations. Commands exit
with 0 on success, 1 for an application error and 2 for invalid usage.

## Grouped HTTP routes

Use `items = http.group("/v1/items", tags=["items"], raises=[missing])` and
`@items.get("/{item_id}")`. An empty suffix addresses the exact prefix.
Use `items.group("/{item_id}", raises=[missing])` to extend the prefix and
inherit the parent's tags and errors. Route-specific errors and tags extend
the group. A custom `http.error(..., title="Item missing", type_base="https://example.org/problems/")`
uses the supplied title and prefixes its code to produce the problem type URI.
Declare shared dependencies
with `needs()` only for methods that use them. Each field is bound on activation.
For direct unit tests, `mounted.testing.bind(View(), service=fake)` supplies all
declared fields on an isolated copy. Use `app.test()` for lifecycle tests.

## Streaming JSON-RPC

A `Channel` multiplexes typed requests and streams over a single authenticated
WebSocket. It accepts a sync or async handshake function taking the socket and
the application connection. Verify browser origins **before** reading cookies.
Return a trusted identity or raise an exception listed in `denied`. An optional
`expires_at` callback returns the credential expiration as an aware datetime.

```python
from collections.abc import AsyncIterator
from dataclasses import dataclass

from mounted import App, Context, Inject, Plugin
from mounted.rpc import Channel, rpc


@dataclass
class Query:
    text: str


chat = rpc.namespace("chat")


class Chat(Plugin, scope="call"):
    @chat.stream("echo")
    async def echo(self, params: Query, actor: Inject[str]) -> AsyncIterator[str]:
        yield f"{actor}: {params.text}"

    @chat.method("length")
    async def length(self, params: Query, actor: Inject[str]) -> int:
        return len(params.text)


def create_app(authenticate):
    return App(
        plugins=[
            Context(str),
            Chat(),
            Channel("/chat", identity=str, authenticate=authenticate),
        ]
    )
```

Declare exactly one object named `params` per operation. The actor is injected
from the verified connection. Use a typed identity in production. A namespace
and individual operations can declare `raises` using the same `http.error`
objects as REST. Operations can require permissions and policies.

Send a JSON-RPC 2.0 request for `chat.echo.open` with `{"text":"hello"}` as
params. The result contains `streamId`. Notifications named `chat.echo` carry
that id with a `payload`, followed by `complete` and an optional `error`.
Call `chat.echo.cancel` with the returned id to cancel. Independent calls
run concurrently (32 outstanding by default). A terminal success follows
commit. Disconnects cancel pending work. No automatic replay is performed.
One Channel owns the namespaces in an app. The older sequential RPC endpoint
can coexist on a different path.

```sh
mounted rpc app.main:app --path /chat --schema openrpc.json --typescript client.ts
mounted rpc app.main:app --path /chat --schema openrpc.json --typescript client.ts --check
```

`app.openrpc(path="/chat")` exports the same document. OpenRPC lists wire
methods and describes notification payloads in `x-rpc-streams`. The client
uses WebSocket and async iterators with explicit cancellation and async disposal.
For in-process ASGI tests use `mounted.testing.rpc.RpcTestClient` inside the app
lifespan.

## Optional WebSocket RPC

Run `uv run mounted dev examples.app.with_rpc:app` for the
[second composition](examples/app/with_rpc.py). It installs an authenticated
`RPC("/rpc", identity=Actor, verify=verify, denied=LoginRequired)` endpoint
and a separate [TasksRPC plugin](examples/app/tasks/rpc.py). Only methods
with `@rpc.method(...)` become reachable. The HTTP contract stays unchanged.

Connect to `ws://127.0.0.1:8000/rpc` with the handshake header
`Authorization: Bearer demo-alice`. Send one JSON object per text frame.

```json
{"id": 1, "method": "tasks.complete", "params": {"task_id": "00000000-0000-0000-0000-000000000001"}}
```

The reply echoes the string or integer ID. A successful call returns a
`result`, and an error returns an `error` object with a public `code`.
Invalid envelopes have a null ID. For example, completing the blocked task
returns `{"id": 2, "error": {"code": "task_blocked"}}` for request 2.

This prototype processes messages sequentially on each connection. The
endpoint verifies the bearer at connection time and checks it against the
original identity before each invocation. Revocation closes the connection.
Each invocation opens its own call scope and transaction. A disconnect
cancels work in progress. Clients with no support for handshake headers
would need a different authentication flow.

## Server-sent events

Push typed updates to a browser over plain HTTP. `SSE()` is an optional plugin.

```python
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from mounted import App, http, sse


@dataclass(frozen=True)
class Progress:
    percent: int


app = App(plugins=[sse.SSE()])


@sse.stream("/jobs/{job}/progress", group=app)
async def progress(
    job: str, last: Annotated[int, http.Header("Last-Event-ID")] = 0
) -> AsyncIterator[sse.Event[Progress]]:
    for percent in range(last + 1, 101):
        yield sse.Event(Progress(percent), id=str(percent))
```

Return `AsyncIterator[T]` for plain payloads or `AsyncIterator[sse.Event[T]]` to
add an `id`, `name` or `retry`. Inputs, authentication, permissions, `raises` and
OpenAPI work as on any HTTP route. Pass an `http.group` or the app itself as
`group`. Plugin methods work without it. `method="POST"` accepts a body. A browser
sends the last received `id` when it reconnects. `sse.LastEventId` declares that
header as an optional string.

The call stays open until the iterator ends. The response status follows the
caller's verification and the first event, or `open_after` (0.5 seconds) if
the first event takes longer. A declared error before that is an ordinary
problem response. A later one is a `problem` event with the same document.
A successful stream ends with a `complete` event after the commit. Close the
browser's `EventSource` on either event, as it reconnects to any ended stream.
Raise `sse.Reconnect` to end a stream without one of them.

A comment is sent every `heartbeat` (15 seconds) while idle. The caller is
verified again at the same interval. A disconnect closes the iterator and rolls back.
Test streams with `mounted.testing.sse.SseTestClient` inside the app lifespan.

Streams outlive ordinary calls. Configure `Database(url, per_operation=is_stream)`
so that they hold no transaction open. uvicorn waits for open streams before it
announces a shutdown. Set `--timeout-graceful-shutdown` to bound that wait.

## Raw WebSockets

`WebSockets()` is an optional plugin for messages that fit no other transport.

| Need | Use |
| --- | --- |
| Push typed updates to a browser | `SSE()` with `@sse.stream` |
| Typed requests and streams over one connection | `Channel` |
| Binary frames, proxies or a protocol you do not control | `WebSockets()` with `@ws.route` |

```python
from mounted import Inject, ws
from starlette.websockets import WebSocket


@ws.route("/rooms/{room}/audio", group=app, raises=[room_closed], permissions=["talk"])
async def audio(room: str, socket: Inject[WebSocket], rate: int = 24000) -> None:
    await socket.accept()
    async for chunk in socket.iter_bytes():
        await socket.send_bytes(transform(chunk, rate))
```

Install `ws.WebSockets(origins=["https://app.example"])`. Mounted checks the
handshake and the handler owns the messages. Path, query, header and cookie
inputs are typed, and the same `http.cookie_auth` or bearer declaration verifies
the caller. Fixed paths win over templates.

A handshake naming a foreign `Origin` is refused. The server's own host and the
listed origins pass, as do clients that send no origin. Behind a proxy, forward
the original Host or list the origin.

| End | Before `accept()` | Afterwards |
| --- | --- | --- |
| Invalid input, caller or origin | Problem response with its status | Not applicable |
| Declared error | Problem response with its status | 1008 with the public code as reason |
| Unexpected error, logged | Problem response 500 | 1011 `internal_error` |
| Credentials expired | Not applicable | 4401 `credentials_expired` |
| Handler returns | 403 | 1000 after the commit |

The whole connection is one call. Returning commits, while an escaping
`WebSocketDisconnect` rolls back. The caller is verified again every `recheck`
(15 seconds). Sockets are absent from OpenAPI. The notes on database transactions
and shutdown for event streams apply here as well.

## JWT and authorization

Install the `auth` extra for JWT verification. Configure a trusted issuer,
audience and one fixed algorithm per verifier. The application supplies a
public RSA key for RS256 or a symmetric key of at least 32 bytes for HS256.
See [PyJWT's verification options](https://pyjwt.readthedocs.io/en/stable/api.html#jwt.decode)
and [RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html#section-3).

```python
import os
from pathlib import Path

from mounted import App, Inject
from mounted.auth import JWT, Policy, Principal, role

auth = JWT(
    key=Path(os.environ["MOUNTED_PUBLIC_KEY_FILE"]).read_bytes(),
    algorithm="RS256",
    issuer=os.environ["MOUNTED_ISSUER"],
    audience=os.environ["MOUNTED_AUDIENCE"],
)
app = App(plugins=[auth])
own = Policy("own-account", lambda user, args: user.subject == args["account"])


@app.get("/accounts/{account}", permissions=["account:read"], policies=[role("member"), own])
async def account_details(account: str, user: Inject[Principal]) -> dict[str, str]:
    return {"subject": user.subject}
```

The verifier requires `iss`, `aud`, `exp` and `sub`. Numeric dates use integer
seconds. It combines the `permissions` string array and space-separated
`scope` into a set. The optional `roles` claim is a string array.
Installing the verifier leaves public routes public. Request `Principal`
or declare access rules to require credentials.

All declared permissions and policies must pass. Predicates receive the
verified principal and validated public arguments with defaults. Sync and
async checks run before call-scoped services are activated. Invalid credentials
produce 401. A denied rule produces 403. OpenAPI includes `x-permissions` and
`x-policies`, and `mounted inspect` lists both. Apply rules independently to
`@rpc.method` and configure `RPC(..., identity=Principal, verify=auth.verify,
denied=LoginRequired)` with `LoginRequired` from `mounted.auth`.

The [Notes example](examples/notes/__init__.py) combines PostgreSQL with
authenticated CRUD. Configure the three variables above plus
`MOUNTED_DATABASE_URL` as described below, then run

```sh
uv run --extra postgres --extra auth python -m examples.notes.main
uv run --extra postgres --extra auth mounted dev examples.notes.main:app
```

Use an access token from your issuer in Swagger UI at `/docs`. The app uses
`notes:read`, `notes:write` and `notes:delete`. Deletion also requires the
`editor` role. Every database lookup is restricted to the token subject.
Token issuance and automatic key rotation remain with your identity provider.

## SQL transaction boundaries and migrations

When a handler waits on a remote service, use
`Database(url, per_operation=is_stream, migrations=directory)`, with
`is_stream` from `mounted`. Bind repositories via
`mounted.sqlalchemy.repository(Port, Implementation)`. An implementation
takes one typed AsyncSession and any other declared dependencies. Finite
calls share an atomic unit of work. For selected long calls, each public
async repository method gets a fresh implementation and transaction. Return
detached domain objects and keep each atomic change within one method.
Earlier commits survive cancellation, validation failure and disconnect.
Guard concurrent aggregate updates with a revision or equivalent check.
The graph rejects raw AsyncSession dependencies in those calls. For explicit
boundaries, inject `Transactions` and use `async with transactions() as session`.

A configured Alembic directory enables a startup check against the applied
heads. The CLI uses the engine configuration without starting the app. In
`env.py`, use `context.config.attributes["connection"]` and your model metadata.

```sh
mounted db app.main:app current
mounted db app.main:app history
mounted db app.main:app upgrade head
mounted db app.main:app check
mounted db app.main:app revision --autogenerate -m add_items
```

## PostgreSQL and SQLAlchemy

Install the `postgres` extra to use the async SQLAlchemy plugin. The example
uses the original domain, use cases and HTTP handlers with a SQL repository.
Set `MOUNTED_DATABASE_URL` to an asyncpg URL for a dedicated demo database
(`postgresql+asyncpg://user:password@localhost/db`). Then run

```sh
uv run --extra postgres python -m examples.app.postgres
uv run --extra postgres mounted dev examples.app.postgres:app
```

The first command creates and seeds the example table, preserving existing
rows. Schema management is an explicit application responsibility. The
server never runs DDL. As in the in-memory demo, use the test tokens locally.

```python
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mounted import App, Inject
from mounted.sqlalchemy import Database

app = App(plugins=[Database(lambda: os.environ["MOUNTED_DATABASE_URL"])])


@app.get("/database")
async def database(session: Inject[AsyncSession]) -> int:
    return await session.scalar(text("select 1"))
```

The URL factory runs at startup. The engine is application-scoped. Services
that request `AsyncSession` in the same call share one session. Let the
runtime commit the transaction after successful rendering. Use `flush()`
when a handler needs database-generated values before returning. Errors or
cancellation roll back and release the session. Shutdown disposes the pool.
The demo locks the selected row until the transaction ends, which serializes
concurrent completion attempts and also locks reads in this small example.

The default test suite uses SQLite. Set `MOUNTED_TEST_DATABASE_URL` to a
dedicated PostgreSQL test database to run the same tests and the deferred
constraint and concurrency cases. Each test creates and drops its own schema.
CI provides an ephemeral PostgreSQL service.

## Testing

Install the `test` extra for client and pytest dependencies. Each call to
`app.test()` compiles a separate app, including its own middleware and
startup and shutdown. It works while the original app is serving traffic.

```python
from examples.app.main import app, make_store
from examples.app.tasks.infrastructure import MemoryStore

store = make_store()
with app.test(
    overrides={MemoryStore: store}, headers={"Authorization": "Bearer demo-alice"}
) as client:
    response = client.post("/tasks/00000000-0000-0000-0000-000000000001/completion")
    assert response.json()["status"] == "done"
    assert store.writes == 1
```

Use `async with app.test() as client` and `await client.get("/health")` for
async HTTP tests. The sync client also provides `websocket_connect`.
Override a key with a class or typed factory to preserve its lifetime.
An app-scoped instance is passed through directly so the test can inspect
it. Supply a fresh instance per test. An explicit `Service` can change the
lifetime subject to the usual build checks. Override a context with its own
declaration, such as a test `http.bearer` verifier.

For pytest, put the following in your top-level `conftest.py`. Tests can
request `mounted_client` or `mounted_async_client`. Optionally define a
`mounted_overrides` fixture returning a mapping of replacements.

```python
import pytest
from examples.app.main import app

pytest_plugins = ["mounted.testing.pytest"]


@pytest.fixture
def mounted_app():
    return app
```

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

## Writing an integration

1. Use a frozen dataclass as your recipe. Give it a `name` and optionally a
   `needs` tuple of extra service keys. Return `registration(recipe)` from the
   decorator. Each recipe type has a separate name registry.
2. Install a `Plugin` with `accepts = Recipe`. In `setup(scope)`, iterate
   `scope.runtime.plan.handlers_for(Recipe)`. The handler exposes the public
   signature, recipe and owner. Register each subscription and immediately call
   `scope.effect(unsubscribe)` with a sync or async cleanup function.
3. For each delivery open `async with scope.runtime.call(handler) as call`.
   Authenticate and validate the payload, then
   `await call.invoke(arguments, context={Actor: verified_actor})`.
   Declare trusted keys via `Context(Actor)` in `services`. The context must
   match the handler's required keys exactly. Serialize the result inside the
   block and deliver it after exit. See [the complete example](tests/test_extension.py).

For an ASGI integration, set the plugin's `protocol` to the ASGI scope type
and implement `transport(runtime)` to return an ASGI callable during build.
Use `async with runtime.connection() as connection` for a long-lived session,
then `async with connection.call(handler) as call` for each message in its
owning task. Register connection cleanup with `connection.effect(...)`.

To answer HTTP requests in another way, derive a recipe from `http.Route` and
implement `endpoint(runtime, contract)` on the plugin accepting it. It returns an
async function from request to response. Routing, the compiled inputs, errors
and OpenAPI stay shared. Override `payload` and `media` on the recipe if its result
wraps the public type. Set `stream = True` on a recipe whose calls stay open,
so that `is_stream(handler)` recognizes it. See [the SSE plugin](src/mounted/sse.py).

To serve WebSockets on path templates, implement `websocket_routes(runtime)` and
return a mapping of templates to ASGI callables. The app sets `path_params`.
See [the WebSocket plugin](src/mounted/ws.py).

Run a standalone plan with `async with Runtime(plan)`. A service or plugin can
register cleanup in `setup(scope)`. Call-scoped resources can enlist one unit
with `scope.participate(unit)`. Its async `commit()` runs after successful
rendering. Errors and cancellation trigger `rollback()`. Hooks for `Started`,
`CallFinished` and `Stopping` receive immutable events. Observer exceptions
are logged separately.

## Ownership compatibility

The default kernel uses only the standard library. The test matrix also runs
the same activation, cleanup, concurrency and rollback scenarios using the
unmodified Harnessed `kernel.Scope` behind the small `Owner` protocol. Set
`HARNESSED_SOURCE` to a Harnessed checkout before running pytest to reproduce
this locally. CI pins the source revision. The test imports the kernel directory
as a top-level package, bypassing initialization of the agent SDK. There is no
runtime dependency on that checkout or a separately published kernel.
