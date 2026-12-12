import asyncio
import json
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import httpx2 as httpx
from fastapi.testclient import TestClient

from examples.app.identity import ALICE
from examples.app.main import create_app, make_store
from examples.app.tasks.infrastructure import MemoryStore

FIRST = f"/tasks/{UUID(int=1)}"
BLOCKED = f"/tasks/{UUID(int=2)}"
FOREIGN = f"/tasks/{UUID(int=3)}"
ABSENT = f"/tasks/{UUID(int=4)}"
AS_ALICE = {"Authorization": "Bearer demo-alice"}
AS_BOB = {"Authorization": "Bearer demo-bob"}


def test_domain_runs_with_only_the_standard_library():
    root = Path(__file__).resolve().parents[1]
    code = """
import asyncio
import sys
from uuid import UUID
from examples.app.tasks.domain import Status, Task, TaskBlocked
from examples.app.tasks.application import TaskService

class Repo:
    writes = 0

    async def find(self, task_id, *, owner_id):
        return self.task

    async def save(self, task):
        self.task = task
        self.writes += 1

async def run():
    repo = Repo()
    key, owner = UUID(int=1), UUID(int=2)
    repo.task = Task(key, owner, Status.OPEN)
    service = TaskService(repo)
    done = await service.complete(key, owner_id=owner)
    assert done.status is Status.DONE
    assert await service.complete(key, owner_id=owner) is done
    repo.task = Task(key, owner, Status.BLOCKED)
    try:
        await service.complete(key, owner_id=owner)
    except TaskBlocked:
        pass
    else:
        raise AssertionError("blocked task was completed")
    assert repo.writes == 1

asyncio.run(run())
assert 'mounted' not in sys.modules
"""
    subprocess.run([sys.executable, "-S", "-E", "-c", code], cwd=root, check=True)


def test_completion_error_matrix_is_the_live_contract():
    store = make_store()

    def factory() -> MemoryStore:
        return store

    app = create_app(factory)
    with TestClient(app) as client:
        spec = client.get("/openapi.json").json()
        operation = spec["paths"]["/tasks/{task_id}/completion"]["post"]
        assert operation["operationId"] == "tasks.complete"
        assert set(operation["responses"]) == {"200", "401", "404", "409", "422", "500"}
        assert "owner_id" not in json.dumps(spec)
        assert [p["name"] for p in operation["parameters"]] == ["task_id"]
        assert "requestBody" not in operation
        assert operation["security"] == [{"Bearer": []}]

        def check_error(path, headers, status, code, **kwargs):
            result = client.post(path + "/completion", headers=headers, **kwargs)
            assert result.status_code == status
            assert result.headers["content-type"] == "application/problem+json"
            assert result.json() == {
                "type": f"urn:mounted:problem:{code}",
                "status": status,
                "code": code,
                "title": code.replace("_", " ").capitalize(),
            }
            schema = operation["responses"][str(status)]["content"]["application/problem+json"][
                "schema"
            ]
            assert {k: v["const"] for k, v in schema["properties"].items()} == result.json()
            return result.content

        check_error(FIRST, {}, 401, "login_required")
        check_error(FIRST, {"Authorization": "Bearer invalid"}, 401, "login_required")
        check_error(BLOCKED, AS_ALICE, 409, "task_blocked")
        check_error("/tasks/no", AS_ALICE, 422, "invalid_input")
        check_error(FIRST, AS_BOB, 422, "invalid_input", json={"owner_id": str(ALICE.user_id)})
        assert check_error(ABSENT, AS_ALICE, 404, "task_missing") == check_error(
            FOREIGN, AS_ALICE, 404, "task_missing"
        )
        assert store.writes == 0
        for _ in range(2):
            result = client.post(FIRST + "/completion", headers=AS_ALICE)
            assert result.status_code == 200 and result.json() == {
                "id": str(UUID(int=1)),
                "status": "done",
            }
        assert store.writes == 1
        assert client.get(FIRST, headers=AS_ALICE).json() == result.json()
        assert client.get(FIRST, headers=AS_BOB).status_code == 404


def test_task_commit_failure_matches_contract_and_leaves_store_unchanged():
    class BrokenDict(dict):
        def update(self, items):
            if items:
                raise RuntimeError("sensitive store information")

    store = make_store()
    store.tasks = BrokenDict(store.tasks)

    def factory() -> MemoryStore:
        return store

    with TestClient(create_app(factory)) as client:
        result = client.post(FIRST + "/completion", headers=AS_ALICE)
        assert result.status_code == 500 and result.json()["code"] == "internal_error"
        assert "sensitive" not in result.text
        assert client.get(FIRST, headers=AS_ALICE).json()["status"] == "open"


async def test_two_apps_reuse_the_feature_with_independent_stores():
    a, b = create_app(), create_app()

    def client(app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async with b.runtime, client(b) as second:
        async with a.runtime, client(a) as first:
            results = await asyncio.gather(
                first.post(FIRST + "/completion", headers=AS_ALICE),
                first.post(FOREIGN + "/completion", headers=AS_BOB),
                second.get(FIRST, headers=AS_ALICE),
            )
            assert [r.json()["status"] for r in results] == ["done", "done", "open"]
        assert (await second.get(FOREIGN, headers=AS_BOB)).json()["status"] == "open"
