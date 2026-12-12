import json

import pytest
from pydantic import SecretStr

from mounted import App, BuildError, Plugin, http, needs
from mounted.cli import main
from mounted.inspection import inspect_app
from mounted.settings import Settings


class Mail(Settings):
    port: int = 25
    password: SecretStr


class MailPlugin(Plugin):
    config = needs(Mail)

    @http.get("/port")
    def port(self) -> int:
        return self.config.port


def test_precedence_and_plugin_isolation(tmp_path, monkeypatch):
    file = tmp_path / "settings.env"
    file.write_text("MAIL_PORT=50\nMAIL_PASSWORD=hidden\n", encoding="utf-8")
    monkeypatch.setenv("MAIL_PORT", "100")
    settings = Mail.load(prefix="MAIL_", env_file=file)
    override = Mail.load(prefix="MAIL_", env_file=file, port=200)
    a, b = [App(plugins=[cfg.plugin(lambda _: MailPlugin())]) for cfg in (settings, override)]
    with a.test() as first, b.test() as second:
        assert first.get("/port").json() == 100
        assert second.get("/port").json() == 200
    assert "hidden" not in inspect_app(a) + str(a.openapi())


def test_settings_diagnostic_omits_raw_values(monkeypatch, capsys):
    monkeypatch.setenv("MOUNTED_DATABASE_URL", "hidden")
    monkeypatch.setenv("MOUNTED_PUBLIC_KEY_FILE", "hidden/key")
    with pytest.raises(BuildError, match="MOUNTED_PORT") as err:
        Mail.load(port="hidden", password="secret")
    assert "hidden" not in str(err.value)
    assert main(["check", "examples.notes.main:app", "--json"]) == 1
    output = capsys.readouterr()
    assert not output.out and "hidden" not in output.err
    issue = json.loads(output.err)
    assert issue["code"] == "settings" and issue["owner"] == "NotesSettings"
    assert "MOUNTED_PUBLIC_KEY_FILE" in issue["message"]
    assert main(["check", "examples.app.main:app", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["handlers"] == 3
