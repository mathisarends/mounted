import asyncio
import logging
from collections.abc import Callable
from typing import Annotated

import pytest
from pydantic import BaseModel
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from mounted import App, BuildError, Call, Inject, Plugin, Service, http, ws
from mounted.auth import Principal
from mounted.events import EventBus, Feed, Subscription


class Denied(Exception):
    pass


class RoomClosed(Exception):
    pass


class Settings(BaseModel):
    volume: int


ROOM_CLOSED = http.error(RoomClosed, status=409, code="room_closed")


class Unit:
    log: list[str] = []

    def setup(self, scope: Call) -> None:
        scope.participate(self)

    async def commit(self) -> None:
        self.log.append("commit")

    async def rollback(self) -> None:
        self.log.append("rollback")


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(Unit, "log", [])
    return Unit.log


def verify_token(token: str) -> Principal:
    if token == "invalid":
        raise Denied
    return Principal(token, frozenset({"talk"} if token == "ada" else ()))


def cookie(verify: Callable = verify_token) -> http.CookieAuth:
    error = http.error(Denied, status=401, code="login_required")
    return http.cookie_auth(Principal, "session", verify, error=error)


def refused(client: TestClient, path: str, **options) -> tuple[int, str]:
    with (
        pytest.raises(WebSocketDenialResponse) as caught,
        client.websocket_connect(path, **options),
    ):
        pass
    assert caught.value.headers["content-type"] == "application/problem+json"
    return caught.value.status_code, caught.value.json()["code"]


def serve_echo(app: App, path: str = "/echo", **options) -> None:
    @ws.route(path, group=app, **options)
    async def echo(socket: Inject[WebSocket]) -> None:
        await socket.accept()
        async for text in socket.iter_text():
            await socket.send_text(text)


def serve_private(app: App) -> None:
    @ws.route("/private", group=app, permissions=["talk"])
    async def private(socket: Inject[WebSocket], user: Inject[Principal]) -> None:
        await socket.accept()
        await socket.send_text(user.subject)
        await socket.receive_text()


class TestMessages:
    def test_path_query_and_header_inputs_are_typed(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/rooms/{room}", group=app)
        async def talk(
            room: int,
            socket: Inject[WebSocket],
            rate: int = 24000,
            device: Annotated[str, http.Header("X-Device")] = "none",
        ) -> None:
            await socket.accept()
            await socket.send_json([room, rate, device])

        with app.test() as client:
            with client.websocket_connect(
                "/rooms/7?rate=16000", headers={"X-Device": "mic"}
            ) as socket:
                assert socket.receive_json() == [7, 16000, "mic"]
                assert socket.receive()["code"] == 1000
            assert refused(client, "/rooms/lobby") == (422, "invalid_input")
            assert refused(client, "/rooms/7?rat=1") == (422, "invalid_input")

    def test_binary_frames_pass_through_unchanged(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/audio", group=app)
        async def audio(socket: Inject[WebSocket]) -> None:
            await socket.accept(subprotocol="pcm")
            async for chunk in socket.iter_bytes():
                await socket.send_bytes(chunk[::-1])

        with (
            app.test() as client,
            client.websocket_connect("/audio", subprotocols=["pcm"]) as socket,
        ):
            assert socket.accepted_subprotocol == "pcm"
            socket.send_bytes(b"\x00\x01")
            assert socket.receive_bytes() == b"\x01\x00"

    def test_fixed_path_wins_over_a_template(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/rooms/{room}", group=app)
        async def room(room: str, socket: Inject[WebSocket]) -> None:
            await socket.accept()
            await socket.send_text("template")

        @ws.route("/rooms/lobby", group=app)
        async def lobby(socket: Inject[WebSocket]) -> None:
            await socket.accept()
            await socket.send_text("fixed")

        with app.test() as client:
            with client.websocket_connect("/rooms/lobby") as socket:
                assert socket.receive_text() == "fixed"
            with client.websocket_connect("/rooms/other") as socket:
                assert socket.receive_text() == "template"
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect("/rooms/lobby/more"),
            ):
                pytest.fail("unknown path")

    def test_same_path_serves_http_and_websocket(self) -> None:
        app = App(plugins=[ws.WebSockets()])
        serve_echo(app, "/rooms")

        @app.get("/rooms")
        def rooms() -> list[str]:
            return ["lobby"]

        with app.test() as client:
            assert client.get("/rooms").json() == ["lobby"]
            with client.websocket_connect("/rooms") as socket:
                socket.send_text("hi")
                assert socket.receive_text() == "hi"


class TestHandshake:
    def test_credentials_and_permissions_are_checked_before_the_handler(self) -> None:
        app = App(plugins=[ws.WebSockets(), cookie()])
        serve_private(app)
        with app.test() as client:
            assert refused(client, "/private") == (401, "login_required")
            client.cookies.set("session", "invalid")
            assert refused(client, "/private") == (401, "login_required")
            client.cookies.set("session", "bob")
            assert refused(client, "/private") == (403, "forbidden")
            client.cookies.set("session", "ada")
            with client.websocket_connect("/private") as socket:
                assert socket.receive_text() == "ada"

    @pytest.mark.parametrize("origin", ["https://evil.example", "null", "https://testserver.evil"])
    def test_foreign_origin_is_refused(self, origin: str) -> None:
        app = App(plugins=[ws.WebSockets()])
        serve_echo(app)
        with app.test() as client:
            headers = {"Origin": origin}
            assert refused(client, "/echo", headers=headers) == (403, "forbidden_origin")

    @pytest.mark.parametrize("origin", ["http://testserver", "https://App.example"])
    def test_same_and_configured_origins_are_accepted(self, origin: str) -> None:
        app = App(plugins=[ws.WebSockets(origins=["https://app.example/"])])
        serve_echo(app)
        with (
            app.test() as client,
            client.websocket_connect("/echo", headers={"Origin": origin}) as socket,
        ):
            socket.send_text("hi")
            assert socket.receive_text() == "hi"

    async def test_server_without_denial_responses_receives_a_close(self) -> None:
        app = App(plugins=[ws.WebSockets(), cookie()])
        serve_private(app)
        sent = []

        async def receive() -> dict:
            return {"type": "websocket.connect"}

        async def send(message: dict) -> None:
            sent.append(message)

        async with app.runtime:
            scope = {"type": "websocket", "path": "/private", "query_string": b"", "headers": []}
            await app(scope, receive, send)
        assert sent == [{"type": "websocket.close", "code": 1008, "reason": "login_required"}]


class TestEnd:
    def test_declared_error_closes_with_its_code(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/room/{accept}", group=app, raises=[ROOM_CLOSED])
        async def room(accept: bool, socket: Inject[WebSocket]) -> None:
            if accept:
                await socket.accept()
            raise RoomClosed

        with app.test() as client:
            assert refused(client, "/room/false") == (409, "room_closed")
            with client.websocket_connect("/room/true") as socket:
                message = socket.receive()
                assert (message["code"], message["reason"]) == (1008, "room_closed")

    def test_unexpected_error_is_logged_and_hidden(self, caplog: pytest.LogCaptureFixture) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/broken", group=app)
        async def broken(socket: Inject[WebSocket]) -> None:
            await socket.accept()
            raise RuntimeError("secret")

        with (
            caplog.at_level(logging.ERROR, "mounted.ws"),
            app.test() as client,
            client.websocket_connect("/broken") as socket,
        ):
            message = socket.receive()
            assert (message["code"], message["reason"]) == (1011, "internal_error")
        assert "secret" in caplog.text

    @pytest.mark.parametrize(("tolerant", "outcome"), [(True, "commit"), (False, "rollback")])
    def test_escaping_disconnect_rolls_back(
        self, log: list[str], tolerant: bool, outcome: str
    ) -> None:
        app = App(plugins=[ws.WebSockets(), Service(Unit, scope="call")])

        @ws.route("/talk", group=app)
        async def talk(socket: Inject[WebSocket], unit: Inject[Unit]) -> None:
            await socket.accept()
            if tolerant:
                async for _ in socket.iter_text():
                    pass
            else:
                await socket.receive_text()

        with app.test() as client, client.websocket_connect("/talk"):
            pass
        assert log == [outcome]

    def test_socket_closes_when_the_credentials_expire(self, log: list[str]) -> None:
        valid = True

        def verify(token: str) -> Principal:
            return verify_token(token if valid else "invalid")

        app = App(
            plugins=[ws.WebSockets(recheck=0.02), cookie(verify), Service(Unit, scope="call")]
        )

        @ws.route("/talk", group=app)
        async def talk(
            socket: Inject[WebSocket], user: Inject[Principal], unit: Inject[Unit]
        ) -> None:
            await socket.accept()
            await socket.send_text(user.subject)
            await asyncio.sleep(60)

        with app.test() as client:
            client.cookies.set("session", "ada")
            with client.websocket_connect("/talk") as socket:
                assert socket.receive_text() == "ada"
                valid = False
                message = socket.receive()
                assert (message["code"], message["reason"]) == (4401, "credentials_expired")
        assert log == ["rollback"]

    def test_own_timeout_of_the_handler_is_not_an_expiry(self) -> None:
        app = App(plugins=[ws.WebSockets(), cookie()])

        @ws.route("/slow", group=app)
        async def slow(socket: Inject[WebSocket], user: Inject[Principal]) -> None:
            await socket.accept()
            async with asyncio.timeout(0.01):
                await asyncio.sleep(60)

        with app.test() as client:
            client.cookies.set("session", "ada")
            with client.websocket_connect("/slow") as socket:
                assert socket.receive()["code"] == 1011


class TestDeclaration:
    def test_socket_without_the_plugin_is_a_build_error(self) -> None:
        app = App()
        serve_echo(app)
        with pytest.raises(BuildError):
            app.build()

    def test_conflicting_templates_are_a_build_error(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/rooms/{room}", group=app)
        async def by_room(room: str, socket: Inject[WebSocket]) -> None:
            await socket.accept()

        @ws.route("/rooms/{name}", group=app)
        async def by_name(name: str, socket: Inject[WebSocket]) -> None:
            await socket.accept()

        with pytest.raises(BuildError, match="Conflicting WebSocket"):
            app.build()

    def test_conflict_with_another_socket_plugin_is_a_build_error(self) -> None:
        feed = Feed(str, str, str)
        subscription = Subscription("/echo", feed, permission="x", verify=verify_token)
        app = App(plugins=[ws.WebSockets(), Service(EventBus), subscription])
        serve_echo(app)
        with pytest.raises(BuildError, match="Conflicting WebSocket"):
            app.build()

    def test_handshake_cannot_declare_a_body(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/settings", group=app)
        async def settings(settings: Settings, socket: Inject[WebSocket]) -> None:
            await socket.accept()

        with pytest.raises(BuildError, match="no body"):
            app.build()

    def test_result_must_be_none(self) -> None:
        app = App(plugins=[ws.WebSockets()])

        @ws.route("/result", group=app)
        async def result(socket: Inject[WebSocket]) -> int:
            return 1

        with pytest.raises(BuildError, match="Unexpected result"):
            app.build()

    def test_plugin_method_inherits_prefix_and_errors_of_a_group(self) -> None:
        rooms = http.group("/rooms", raises=[ROOM_CLOSED])

        class Rooms(Plugin):
            @ws.route("/{room}", group=rooms)
            async def talk(self, room: str, socket: Inject[WebSocket]) -> None:
                raise RoomClosed

        with App(plugins=[ws.WebSockets(), Rooms()]).test() as client:
            assert refused(client, "/rooms/a") == (409, "room_closed")

    @pytest.mark.parametrize("options", [{"recheck": 0}, {"origins": "https://app.example"}])
    def test_invalid_configuration_is_rejected(self, options: dict) -> None:
        with pytest.raises(ValueError, match="positive|list of origins"):
            ws.WebSockets(**options)
