import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import pytest

from mounted import App, BuildError, Call, Inject, Plugin, Service, http, sse
from mounted.auth import Principal
from mounted.testing.sse import SseTestClient, SseTestEvent


class Denied(Exception):
    pass


class OutOfStock(Exception):
    pass


OUT_OF_STOCK = http.error(OutOfStock, status=409, code="out_of_stock")


@dataclass(frozen=True)
class Progress:
    percent: int


class Unit:
    """Record the order of events around the commit boundary."""

    log: list[str] = []
    fails = False

    def setup(self, scope: Call) -> None:
        scope.participate(self)

    async def commit(self) -> None:
        if self.fails:
            raise RuntimeError("commit failed")
        self.log.append("commit")

    async def rollback(self) -> None:
        self.log.append("rollback")


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(Unit, "log", [])
    return Unit.log


def bearer(verify: Callable) -> http.Bearer:
    error = http.error(Denied, status=401, code="login_required")
    return http.bearer(Principal, verify, error=error)


def serve_subject(app: App) -> None:
    @sse.stream("/mine", group=app, permissions=["read"])
    async def mine(user: Inject[Principal]) -> AsyncIterator[str]:
        yield user.subject
        await asyncio.sleep(60)


def serve_one(app: App) -> None:
    @sse.stream("/one", group=app)
    async def one(unit: Inject[Unit]) -> AsyncIterator[int]:
        yield 1


def serve_progress(app: App) -> None:
    @sse.stream("/progressing", group=app, raises=[OUT_OF_STOCK])
    async def progressing() -> AsyncIterator[sse.Event[Progress]]:
        yield sse.Event(Progress(1))


class TestEvents:
    async def test_plain_values_become_typed_data_and_end_with_complete(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/progress/{steps}", group=app)
        async def progress(steps: int) -> AsyncIterator[Progress]:
            for step in range(steps):
                yield Progress(step)

        async with app.runtime, SseTestClient(app, "/progress/2") as client:
            assert client.status == 200
            assert client.headers["content-type"].startswith("text/event-stream")
            assert client.headers["cache-control"] == "no-cache"
            assert "content-length" not in client.headers
            assert await client.events() == [
                SseTestEvent({"percent": 0}),
                SseTestEvent({"percent": 1}),
                SseTestEvent({}, "complete"),
            ]

    async def test_resume_after_the_last_received_id(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/log", group=app)
        async def entries(last: sse.LastEventId = None) -> AsyncIterator[sse.Event[int]]:
            for number in range(int(last or 0) + 1, 4):
                yield sse.Event(number, id=str(number), name="entry", retry=100)

        async with (
            app.runtime,
            SseTestClient(app, "/log", headers={"Last-Event-ID": "2"}) as client,
        ):
            assert await client.next_event() == SseTestEvent(3, "entry", "3", 100)
            assert (await client.next_event()).name == "complete"

    async def test_post_body_configures_the_stream(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/ask", group=app, method="POST")
        async def ask(question: Progress) -> AsyncIterator[int]:
            yield question.percent

        async with (
            app.runtime,
            SseTestClient(app, "/ask", method="POST", json_body={"percent": 7}) as client,
        ):
            assert (await client.next_event()).data == 7

    async def test_keepalive_while_the_handler_is_idle(self) -> None:
        app = App(plugins=[sse.SSE(heartbeat=0.02, open_after=0.02)])

        @sse.stream("/idle", group=app)
        async def idle() -> AsyncIterator[int]:
            await asyncio.sleep(60)
            yield 1

        async with app.runtime, SseTestClient(app, "/idle") as client:
            assert await client.next_frame() == ": connected"
            assert await client.next_frame() == ": keepalive"

    @pytest.mark.parametrize("field", [{"id": "a\nb"}, {"name": "problem"}, {"retry": -1}])
    def test_event_fields_cannot_break_the_framing(self, field: dict) -> None:
        with pytest.raises(ValueError, match="single lines|reserved|retry"):
            sse.Event(1, **field)


class TestFailures:
    async def test_error_before_the_first_event_is_an_http_problem(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/stock", group=app, raises=[OUT_OF_STOCK])
        async def stock() -> AsyncIterator[int]:
            raise OutOfStock
            yield

        async with app.runtime, SseTestClient(app, "/stock") as client:
            assert client.status == 409
            assert (await client.json())["code"] == "out_of_stock"

    async def test_error_after_the_first_event_is_a_problem_event(self, log: list[str]) -> None:
        app = App(plugins=[sse.SSE(), Service(Unit, scope="call")])

        @sse.stream("/stock", group=app, raises=[OUT_OF_STOCK])
        async def stock(unit: Inject[Unit]) -> AsyncIterator[int]:
            yield 1
            raise OutOfStock

        async with app.runtime, SseTestClient(app, "/stock") as client:
            first, last = await client.events()
            assert first.data == 1
            assert (last.name, last.data["code"]) == ("problem", "out_of_stock")
        assert log == ["rollback"]

    async def test_unexpected_error_is_logged_and_hidden(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/broken", group=app)
        async def broken() -> AsyncIterator[int]:
            yield 1
            raise RuntimeError("secret")

        with caplog.at_level(logging.ERROR, "mounted.sse"):
            async with app.runtime, SseTestClient(app, "/broken") as client:
                assert (await client.events())[-1].data["code"] == "internal_error"
        assert "secret" in caplog.text

    async def test_value_outside_the_declared_type_is_not_sent(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/wrong", group=app)
        async def wrong() -> AsyncIterator[int]:
            yield "secret"

        async with app.runtime, SseTestClient(app, "/wrong") as client:
            assert client.status == 500
            assert "secret" not in str(await client.json())

    async def test_reconnect_ends_without_a_terminal_event(self) -> None:
        app = App(plugins=[sse.SSE()])

        @sse.stream("/lagging", group=app)
        async def lagging() -> AsyncIterator[int]:
            yield 1
            raise sse.Reconnect

        async with app.runtime, SseTestClient(app, "/lagging") as client:
            assert await client.events() == [SseTestEvent(1)]


class TestCallBoundary:
    async def test_complete_is_sent_only_after_the_commit(self, log: list[str]) -> None:
        app = App(plugins=[sse.SSE(), Service(Unit, scope="call")])
        serve_one(app)
        async with app.runtime, SseTestClient(app, "/one") as client:
            assert [event.name for event in await client.events()] == ["message", "complete"]
        assert log == ["commit"]

    async def test_failed_commit_is_a_problem(
        self, log: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(Unit, "fails", True)
        app = App(plugins=[sse.SSE(), Service(Unit, scope="call")])
        serve_one(app)
        async with app.runtime, SseTestClient(app, "/one") as client:
            assert [event.name for event in await client.events()] == ["message", "problem"]

    async def test_disconnect_closes_the_generator_and_rolls_back(self, log: list[str]) -> None:
        app = App(plugins=[sse.SSE(), Service(Unit, scope="call")])

        @sse.stream("/endless", group=app)
        async def endless(unit: Inject[Unit]) -> AsyncIterator[int]:
            try:
                yield 1
                await asyncio.sleep(60)
            finally:
                log.append("closed")

        async with app.runtime:
            async with SseTestClient(app, "/endless") as client:
                await client.next_event()
            assert log == ["closed", "rollback"]
            assert not app.runtime._active

    async def test_shutdown_ends_an_open_stream(self) -> None:
        app = App(plugins=[sse.SSE()], shutdown_timeout=0.05)

        @sse.stream("/endless", group=app)
        async def endless() -> AsyncIterator[int]:
            yield 1
            await asyncio.sleep(60)

        await app.runtime.start()
        async with SseTestClient(app, "/endless") as client:
            await client.next_event()
            await asyncio.wait_for(app.runtime.stop(), 2)
            assert await client.events() == []


class TestAuthentication:
    async def test_slow_verifier_never_opens_the_stream_early(self) -> None:
        async def verify(token: str) -> Principal:
            await asyncio.sleep(0.1)
            raise Denied

        app = App(plugins=[sse.SSE(heartbeat=0.01, open_after=0.01), bearer(verify)])
        serve_subject(app)
        async with (
            app.runtime,
            SseTestClient(app, "/mine", headers={"Authorization": "Bearer x"}) as client,
        ):
            assert client.status == 401
            assert client.headers["www-authenticate"] == "Bearer"

    @pytest.mark.parametrize(
        ("token", "path", "status"),
        [("", "/mine", 401), ("other", "/mine", 403), ("reader", "/mine?x=1", 422)],
    )
    async def test_refused_before_streaming(self, token: str, path: str, status: int) -> None:
        def verify(token: str) -> Principal:
            return Principal(token, frozenset({"read"} if token == "reader" else ()))

        app = App(plugins=[sse.SSE(), bearer(verify)])
        serve_subject(app)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with app.runtime, SseTestClient(app, path, headers=headers) as client:
            assert client.status == status

    async def test_stream_ends_when_the_credentials_expire(self) -> None:
        valid = True

        def verify(token: str) -> Principal:
            if not valid:
                raise Denied
            return Principal(token, frozenset({"read"}))

        app = App(plugins=[sse.SSE(heartbeat=0.05, open_after=0.01), bearer(verify)])
        serve_subject(app)
        async with (
            app.runtime,
            SseTestClient(app, "/mine", headers={"Authorization": "Bearer ada"}) as client,
        ):
            assert (await client.next_event()).data == "ada"
            valid = False
            assert await client.events() == []


class TestDeclaration:
    def test_stream_without_the_plugin_is_a_build_error(self) -> None:
        app = App()
        serve_progress(app)
        with pytest.raises(BuildError, match="EventRoute"):
            app.build()

    @pytest.mark.parametrize("annotation", [int, list[int], AsyncIterator[bytes]])
    def test_result_must_be_an_iterator_of_json_values(self, annotation: type) -> None:
        app = App(plugins=[sse.SSE()])

        async def wrong():
            yield 1

        wrong.__annotations__["return"] = annotation
        sse.stream("/wrong", group=app)(wrong)
        with pytest.raises(BuildError, match="Invalid event stream"):
            app.build()

    def test_operation_names_are_unique_across_routes_and_streams(self) -> None:
        app = App(plugins=[sse.SSE()])
        serve_progress(app)

        @app.get("/other", name="progressing")
        def other() -> int:
            return 1

        with pytest.raises(BuildError, match="Duplicate handler"):
            app.build()

    def test_group_and_plugin_methods_share_prefix_and_tags(self) -> None:
        class Feature(Plugin):
            @sse.stream("/live", group=http.group("/tasks", tags=["tasks"]))
            async def live(self) -> AsyncIterator[int]:
                yield 1

        operation = App(plugins=[sse.SSE(), Feature()]).openapi()["paths"]["/tasks/live"]["get"]
        assert operation["tags"] == ["tasks"]

    def test_openapi_describes_each_item(self) -> None:
        app = App(plugins=[sse.SSE()])
        serve_progress(app)
        operation = app.openapi()["paths"]["/progressing"]["get"]
        item = operation["responses"]["200"]["content"]["text/event-stream"]["itemSchema"]
        reference = item["properties"]["data"]["contentSchema"]["$ref"]
        assert reference.startswith("#/components/schemas/")
        assert "409" in operation["responses"]

    def test_head_never_starts_a_stream(self) -> None:
        app = App(plugins=[sse.SSE()])
        serve_progress(app)
        with app.test() as client:
            assert client.head("/progressing").status_code == 405
