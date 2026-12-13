import json
import subprocess
import sys
from pathlib import Path

import uvicorn

from examples.app.main import app
from mounted.cli import main

TARGET = "examples.app.main:app"
ROOT = Path(__file__).resolve().parents[1]


def run(*args, cwd=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "mounted.cli", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_deterministic_export_across_processes():
    first = run("export", TARGET)
    second = run("export", TARGET)
    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == app.openapi()


def test_inspection_is_offline_and_name_only(capsys):
    assert main(["inspect", TARGET, "tasks.complete"]) == 0
    output = capsys.readouterr().out
    for expected in [
        "POST /tasks/{task_id}/completion",
        "Tasks > TasksHTTP.complete",
        "Actor <- Authentication (call)",
        "TaskService (call)",
        "TaskView",
        "409 task_blocked",
        "500 internal_error",
    ]:
        assert expected in output
    assert "demo-alice" not in output and "object at" not in output
    assert main(["inspect", TARGET]) == 0
    assert "plugin     Tasks" in capsys.readouterr().out
    assert main(["inspect", TARGET, "unknown"]) == 1


def test_check_never_opens_resources_and_failing_export_is_empty(tmp_path):
    (tmp_path / "offline.py").write_text(
        """
from mounted import App, Service, Inject

class DB:
    def __init__(self):
        raise AssertionError("must stay offline")

app = App(plugins=[Service(DB)])
broken = App()

@broken.get("/missing")
def missing(db: Inject[DB]) -> str:
    return "unused"
""",
        encoding="utf-8",
    )
    assert run("check", "offline:app", cwd=tmp_path).returncode == 0
    result = run("export", "offline:broken", cwd=tmp_path)
    assert result.returncode == 1 and not result.stdout
    assert "App.missing -> DB" in result.stderr and "offline.py:" in result.stderr
    assert run("check", "missing-colon").returncode == 2


def test_dev_loads_the_frozen_application(monkeypatch):
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert main(["dev", TARGET, "--port", "9090"]) == 0
    options = {"host": "127.0.0.1", "port": 9090, "lifespan": "on"}
    assert calls == [(app, {**options, "timeout_graceful_shutdown": 10})]
