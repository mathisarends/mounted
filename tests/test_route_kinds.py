from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from starlette.requests import Request
from starlette.responses import Response

from mounted import App, BuildError, Plugin, Runtime, http, is_stream, registration
from mounted.http.adapter import endpoint
from mounted.http.contract import Contract


@dataclass(frozen=True)
class CachedRoute(http.Route):
    max_age: int = 60


class Cache(Plugin):
    accepts = CachedRoute

    def endpoint(
        self, runtime: Runtime, contract: Contract
    ) -> Callable[[Request], Awaitable[Response]]:
        respond = endpoint(runtime, contract)

        async def dispatch(request: Request) -> Response:
            response = await respond(request)
            response.headers["cache-control"] = f"max-age={contract.handler.recipe.max_age}"
            return response

        return dispatch


class Prices(Plugin):
    @registration(CachedRoute("GET", "/prices/{item}", name="price", max_age=5))
    def price(self, item: int) -> int:
        return item * 2


class TestRouteKinds:
    def test_plugin_answers_with_the_shared_contract(self) -> None:
        app = App(plugins=[Cache(), Prices()])

        @app.get("/plain")
        def plain() -> int:
            return 1

        with app.test() as client:
            response = client.get("/prices/4")
            assert response.json() == 8
            assert response.headers["cache-control"] == "max-age=5"
            assert client.get("/prices/cheap").json()["code"] == "invalid_input"
            assert "cache-control" not in client.get("/plain").headers
        operation = app.openapi()["paths"]["/prices/{item}"]["get"]
        assert operation["operationId"] == "price"
        assert set(operation["responses"]) == {"200", "422", "500"}

    def test_accepting_plugin_must_provide_an_endpoint(self) -> None:
        class Silent(Plugin):
            accepts = CachedRoute

        with pytest.raises(BuildError, match="No HTTP endpoint for CachedRoute"):
            App(plugins=[Silent(), Prices()]).build()

    def test_paths_and_operation_names_are_unique_across_kinds(self) -> None:
        app = App(plugins=[Cache(), Prices()])

        @app.get("/prices/{other}")
        def same_path(other: int) -> int:
            return other

        with pytest.raises(BuildError, match="Conflicting GET"):
            app.build()

        app = App(plugins=[Cache(), Prices()])

        @app.get("/other", name="price")
        def same_name() -> int:
            return 1

        with pytest.raises(BuildError, match="Duplicate handler price"):
            app.build()

    def test_stream_recipes_are_recognized_and_have_no_implicit_head(self) -> None:
        @dataclass(frozen=True)
        class OpenRoute(CachedRoute):
            stream: bool = True

        class OpenCache(Cache):
            accepts = OpenRoute

        class Feature(Plugin):
            @registration(OpenRoute("GET", "/open"))
            def open(self) -> int:
                return 1

            @http.get("/closed")
            def closed(self) -> int:
                return 1

        app = App(plugins=[OpenCache(), Feature()])
        assert {h.name: is_stream(h) for h in app.build().handlers} == {
            "open": True,
            "closed": False,
        }
        with app.test() as client:
            assert client.head("/open").status_code == 405
            assert client.head("/closed").status_code == 200
