import asyncio
import json
from dataclasses import dataclass
from uuid import UUID

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from mounted import App, BuildError, Inject, Plugin, Service, http, needs


class Health(Plugin):
    @http.get("/health")
    async def health(self) -> dict[str, str]:
        return {"status": "ok"}


def test_function_and_plugin_public_contracts_match():
    simple = App()

    @simple.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    grouped = App(plugins=[Health()])
    assert simple.build() is simple.build()
    assert simple.openapi() == grouped.openapi()
    for app in (simple, grouped):
        with TestClient(app) as client:
            assert client.get("/health").json() == {"status": "ok"}
            assert client.get("/openapi.json").json() == simple.openapi()
            for method, path, status in [("POST", "/health", 405), ("GET", "/absent", 404)]:
                response = client.request(method, path)
                assert response.status_code == status
                assert response.headers["content-type"] == "application/problem+json"
    with pytest.raises(BuildError, match="frozen.*test_http.py"):
        simple.get("/late")(health)


@dataclass
class Public:
    message: str


@dataclass
class Draft:
    title: str


def test_typed_inputs_and_explicit_projection():
    app = App()

    @app.post("/items/{item_id}", name="items.update")
    async def update(item_id: int, draft: Draft, times: int = 2) -> Public:
        return {"message": f"{item_id}:{draft.title * times}", "secret": "private"}

    with TestClient(app) as client:
        assert client.post("/items/17", json={"title": "a"}).json() == {"message": "17:aa"}
        assert client.post("/items/1?times=3", json={"title": "b"}).json() == {"message": "1:bbb"}
        for path, body in [
            ("/items/z", {"title": "z"}),
            ("/items/1", {"title": "a", "x": 1}),
            ("/items/1?times=z", {"title": "z"}),
            ("/items/1", {}),
        ]:
            assert client.post(path, json=body).status_code == 422
    spec = app.openapi()
    operation = spec["paths"]["/items/{item_id}"]["post"]
    assert operation["operationId"] == "items.update"
    assert operation["parameters"][1]["schema"]["default"] == 2
    assert "requestBody" in operation
    assert spec["components"]["schemas"]["Draft"]["additionalProperties"] is False
    assert "secret" not in json.dumps(spec)


class LoginRequired(Exception):
    pass


async def verify(token):
    if token != "ok":
        raise LoginRequired("bad token")
    return "trusted"


def authentication():
    return http.bearer(
        str, verify, error=http.error(LoginRequired, status=401, code="login_required")
    )


def test_auth_precedes_path_and_body_and_is_only_required_where_used():
    app = App(plugins=[authentication(), Health()])

    @app.post("/tasks/{task}")
    async def update(task: UUID, actor: Inject[str]) -> str:
        return actor

    spec = app.openapi()
    operation = spec["paths"]["/tasks/{task}"]["post"]
    assert operation["security"] == [{"Bearer": []}]
    assert "security" not in spec["paths"]["/health"]["get"]
    assert "actor" not in json.dumps(spec)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/tasks/wrong", content="{").status_code == 401
        client.headers.update({"Authorization": "Bearer bad"})
        response = client.post("/tasks/wrong")
        assert response.status_code == 401 and "bad token" not in response.text
        client.headers.update({"Authorization": "Bearer ok"})
        path = f"/tasks/{UUID(int=1)}"
        assert client.post("/tasks/wrong").status_code == 422
        assert client.post(path, json={"actor": "fake"}).status_code == 422
        assert client.post(path).json() == "trusted"


def test_invalid_http_declarations_fail_offline():
    def first(x: int) -> int:
        return x

    def second(y: int) -> int:
        return y

    app = App()
    app.get("/{x}")(first)
    app.get("/{y}")(second)
    with pytest.raises(BuildError, match="Conflicting"):
        app.build()

    app = App()
    app.get("/{y}")(first)
    with pytest.raises(BuildError, match="placeholder"):
        app.build()

    app = App()

    @app.post("/")
    def ambiguous(x: Draft, y: Draft) -> None:
        pass

    with pytest.raises(BuildError, match="Ambiguous"):
        app.build()

    app = App()
    app.get("/", name="fixed")(first)
    app.get("/other", name="fixed")(second)
    with pytest.raises(BuildError, match="Duplicate"):
        app.build()

    for exception, code in [(KeyError, "missing"), (ValueError, "unknown")]:
        app = App()
        app.get("/", raises=[http.error(ValueError, status=404, code="missing")])(first)
        app.get("/other", raises=[http.error(exception, status=409, code=code)])(second)
        with pytest.raises(BuildError, match="Conflicting"):
            app.build()


class Transaction:
    def setup(self, scope):
        self.log = scope[list]
        self.log.append("open")
        self.fail = False
        scope.participate(self)
        scope.effect(lambda: self.log.append("close"))

    async def commit(self):
        if self.fail:
            raise RuntimeError("private database message")
        self.log.append("commit")

    async def rollback(self):
        self.log.append("rollback")


class Writes(Plugin, scope="call"):
    tx = needs(Transaction)

    @http.post("/{action}", raises=[http.error(KeyError, status=409, code="blocked")])
    async def write(self, action: str) -> int:
        if action == "commit":
            self.tx.fail = True
        if action == "invalid":
            return "invalid"
        if action == "declared":
            raise KeyError("private")
        if action == "unexpected":
            raise RuntimeError("private")
        return 2


def test_validation_and_commit_failure_cannot_send_success():
    log = []

    def store() -> list:
        return log

    app = App(plugins=[Service(list, store), Service(Transaction, scope="call"), Writes()])
    with TestClient(app) as client:
        for path in ("invalid", "commit", "declared", "unexpected"):
            response = client.post("/" + path)
            assert response.status_code == (409 if path == "declared" else 500)
            assert response.json()["code"] == (
                "blocked" if path == "declared" else "internal_error"
            )
            assert "private" not in response.text
            assert log == ["open", "rollback", "close"]
            log.clear()
        assert client.post("/success").json() == 2
        assert log == ["open", "commit", "close"]


async def test_cancelled_request_releases_resources_and_app_remains_usable():
    ready = asyncio.Event()
    log = []

    class Slow(Plugin, scope="call"):
        tx = needs(Transaction)

        @http.get("/work")
        async def work(self, wait: bool = True) -> bool:
            if wait:
                ready.set()
                await asyncio.Event().wait()
            return True

    def store() -> list:
        return log

    app = App(plugins=[Service(list, store), Service(Transaction, scope="call"), Slow()])
    async with (
        app.runtime,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        task = asyncio.create_task(client.get("/work"))
        await asyncio.wait_for(ready.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert log == ["open", "rollback", "close"]
        assert (await client.get("/work?wait=false")).json() is True
        assert log[-2:] == ["commit", "close"]
