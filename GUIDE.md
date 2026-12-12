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
