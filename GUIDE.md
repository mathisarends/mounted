# Building a Mounted application

## Settings and diagnostics

Define settings with Pydantic fields, load them in the composition root and pass
the resulting instance to the plugins that need it.

```python
from pydantic import SecretStr
from mounted.settings import Settings


class Mail(Settings):
    password: SecretStr
    port: int = 587


mail = Mail.load(prefix="MAIL_", env_file=".env")
```

Explicit keyword values win over the process environment, then the optional
dotenv file and defaults. Use a dedicated file per settings class. Unknown
dotenv fields fail validation. The default prefix is `MOUNTED_`, with `__`
for nested fields. No file is loaded implicitly. Use `mail.service()` in the
plugin list and `needs(Mail)` in consumers. Alternatively use
`mail.plugin(lambda cfg: MailPlugin(cfg.port))` to configure the plugin and
bind the settings together.

`mounted check module:app --json` returns composition counts on stdout.
Failures write JSON to stderr with diagnostic codes and repair hints.
The Notes app uses [typed configuration](examples/notes/settings.py).
Set `MOUNTED_DOCS=false` to disable its documentation UIs.

## HTTP telemetry

Call `app.add_middleware(Telemetry)` with `Telemetry` from
`mounted.telemetry`. The outermost middleware sees short-circuited requests
too. `request_id()` returns the server-generated ID inside the handler.
Clients receive it in `X-Request-ID`. Enable INFO logging for `mounted.access`
for one JSON record per request. Route templates replace raw paths. Headers,
query strings, request bodies and exception messages are excluded.

The middleware consumes W3C trace context, emits a server span and records
`mounted.http.requests` and `http.server.request.duration` in seconds.
Configure OpenTelemetry providers and exporters in the host. The default API
does not send data anywhere. The [in-memory test](tests/test_telemetry.py)
shows explicit provider injection through a middleware factory.

## Migrations and list queries

Run `uv run python -m examples.notes.main` before serving the app. It calls
`mounted.migrations.migrate(engine, directory)` to upgrade to the Alembic
head. No DDL runs in ASGI startup. Versioned revisions belong to the app.
The initial revision also recognizes the previous demo's table by column
names and primary key. Only adopt a database from that example. Downgrading
to base drops the table. Use a backup and test schema changes separately.

`GET /notes/page?title=report&sort=-title&limit=10&offset=0` returns
`items`, `total` and `next_offset`. Sorting accepts `id` or `title`
and a leading minus for descending order. Filtering escapes SQL wildcards.
`mounted.queries.paginate` takes the owner's existing SELECT, extra SQL
predicates, a column allowlist and a unique tie breaker. Count and page
are separate queries, so concurrent writes can move an offset boundary.
The original `GET /notes` list remains available.

## Domain events and live updates

Install `Realtime()` and inject `Events` into a call. Record immutable facts
using `events.record(event)`. They are published locally only after a successful
commit. A [feed](examples/notes/changes.py) maps one event type to a subject
and a public payload. Subscribers never receive the private owner field.

With a bearer token granting `notes:read`, open `GET /events/notes` for SSE
or connect a read-only WebSocket at `/ws/notes`. The latter acknowledges
with `{"type":"subscribed"}`. Each subsequent payload contains an ID and an
action. Changes are checked against the subscriber's subject. Both connections
recheck identity during delivery and on idle heartbeats. No SQL session is
held open. Use a client supporting Authorization headers.

This feed is process-local, with no replay. Clients must refresh their list
after a reconnect. A queue of 64 pending items bounds each subscription.
