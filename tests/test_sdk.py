import importlib.util
import os
import shutil
import subprocess

import pytest

from examples.app.main import app
from mounted.cli import main
from mounted.sdk import generate


def test_generated_python_exercises_typed_endpoints(tmp_path):
    path = tmp_path / "tasks.py"
    assert (
        main(["sdk", "examples.app.main:app", "--language", "python", "--output", str(path)]) == 0
    )
    assert path.read_text(encoding="utf-8") == generate(app.openapi(), "python")
    spec = importlib.util.spec_from_file_location("tasks_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    task = "00000000-0000-0000-0000-000000000001"
    with app.test() as http:
        assert module.Client(http).health() == {"status": "ok"}
        with pytest.raises(module.Problem) as denied:
            module.Client(http).tasks_get(task_id=task)
        assert denied.value.status == 401 and denied.value.code == "login_required"
        client = module.Client(http, token="demo-alice")
        assert client.tasks_complete(task_id=task)["status"] == "done"
        assert client.tasks_get(task_id=task)["id"] == task


def test_generated_typescript_compiles_and_runs(tmp_path):
    if not os.getenv("MOUNTED_TEST_TYPESCRIPT"):
        pytest.skip("Set MOUNTED_TEST_TYPESCRIPT=1 for the Node and npx test")
    target = tmp_path / "tasks.ts"
    target.write_text(
        generate(app.openapi(), "typescript")
        + """
const client = new Client("https://example.invalid", "demo")
globalThis.fetch = async (url, opts) => {
  if (!String(url).endsWith("/tasks/a%20b")) throw new Error("encoding")
  if (new Headers(opts?.headers).get("Authorization") !== "Bearer demo") throw new Error("auth")
  return new Response(JSON.stringify({id:"a b",status:"done"}))
}
client.tasks_get({task_id:"a b"}).then((value:TaskView) => {
  if(value.status !== "done") throw new Error("bad response")
})
""",
        encoding="utf-8",
    )
    subprocess.run(
        [
            shutil.which("npx"),
            "--yes",
            "--package",
            "typescript@5.9.3",
            "tsc",
            "--strict",
            "--target",
            "ES2022",
            "--module",
            "commonjs",
            str(target),
        ],
        check=True,
        timeout=100,
    )
    subprocess.run(["node", str(target.with_suffix(".js"))], check=True, timeout=15)
