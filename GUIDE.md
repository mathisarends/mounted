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
