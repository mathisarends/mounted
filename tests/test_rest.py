from dataclasses import dataclass
from typing import Annotated

import pytest
from starlette.middleware.cors import CORSMiddleware
from starlette.testclient import TestClient

from mounted import App, BuildError, Plugin, http


@dataclass
class Note:
    text: str


class Notes(Plugin):
    @http.put("/notes/{key}", summary="Replace a note", tags=["Notes"])
    def replace(
        self, key: int, note: Note, revision: Annotated[int, http.Header("If-Match")]
    ) -> Note:
        """Replace an existing note."""
        return Note(f"{key} {note.text} {revision}")

    @http.delete("/notes/{key}", status=204)
    def remove(self, key: int) -> None:
        pass


def test_rest_and_interactive_documentation():
    app = App(plugins=[Notes()], title="Notes", version="2.1")

    @app.post("/notes", status=201)
    def create(note: Note) -> http.Reply[Note]:
        return http.Reply(note, {"Location": "/notes/1"})

    @app.patch("/notes/{key}")
    def patch(key: int, note: Note, lang: Annotated[str, http.Cookie("language")] = "en") -> Note:
        return Note(f"{lang} {note.text}")

    with TestClient(app) as client:
        for path in ["/docs", "/redoc"]:
            page = client.get(path)
            assert page.status_code == 200 and "/openapi.json" in page.text and "Notes" in page.text
        spec = client.get("/openapi.json").json()
        assert spec == app.openapi()
        assert spec["info"] == {"title": "Notes", "version": "2.1"}
        ops = spec["paths"]["/notes/{key}"]
        assert ops["put"]["summary"] == "Replace a note"
        assert ops["put"]["description"] == "Replace an existing note."
        assert ops["put"]["tags"] == ["Notes"]
        assert ops["put"]["parameters"][-1]["in"] == "header"
        assert ops["patch"]["parameters"][-1]["in"] == "cookie"
        assert "content" not in ops["delete"]["responses"]["204"]
        body = {"text": "a"}
        response = client.post("/notes", json=body)
        assert response.status_code == 201 and response.headers["location"] == "/notes/1"
        assert response.json() == body
        for headers in [{}, {"If-Match": "bad"}]:
            assert client.put("/notes/1", json=body, headers=headers).status_code == 422
        assert client.put("/notes/1", json=body, headers={"If-Match": "5"}).json() == {
            "text": "1 a 5"
        }
        client.cookies.set("language", "de")
        assert client.patch("/notes/1", json=body).json() == {"text": "de a"}
        deleted = client.delete("/notes/1")
        assert deleted.status_code == 204 and deleted.content == b""
        allowed = client.options("/notes/1")
        assert allowed.status_code == 204
        assert allowed.headers["allow"] == "DELETE, OPTIONS, PATCH, PUT"
        assert client.get("/notes/1").headers["allow"] == allowed.headers["allow"]


def test_head_options_and_docs_switch():
    app = App(docs=False)

    @app.get("/status")
    def status() -> str:
        return "ok"

    @app.head("/other")
    def other() -> http.Reply[None]:
        return http.Reply(None, {"ETag": "v1"})

    @app.options("/other")
    def options() -> str:
        return "options"

    with TestClient(app) as client:
        assert client.get("/docs").status_code == client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 200
        head = client.head("/status")
        assert head.status_code == 200 and head.content == b""
        assert head.headers["content-length"] == client.get("/status").headers["content-length"]
        assert client.head("/other").headers["etag"] == "v1"
        assert client.options("/other").json() == "options"


def test_file_input_download_and_streaming():
    app = App()

    @app.post("/echo")
    def upload(doc: http.Upload) -> http.Reply[bytes]:
        return http.Reply(doc.data, {"Content-Disposition": "attachment"})

    @app.get("/stream")
    async def stream() -> http.Stream:
        async def chunks():
            yield b"one"
            yield b"two"

        return http.Stream(chunks())

    with TestClient(app) as client:
        response = client.post("/echo", files={"doc": ("a.bin", b"raw\x00")})
        assert (
            response.content == b"raw\x00"
            and response.headers["content-disposition"] == "attachment"
        )
        assert client.post("/echo", files={"wrong": ("a", b"")}).status_code == 422
        assert (
            client.post("/echo", files={"doc": ("a", b"")}, data={"extra": "x"}).status_code == 422
        )
        assert client.get("/stream").content == b"onetwo"
        spec = app.openapi()["paths"]["/echo"]["post"]
        assert "multipart/form-data" in spec["requestBody"]["content"]
        assert "application/octet-stream" in spec["responses"]["200"]["content"]


def test_middleware_order_and_cors_preflight():
    events = []

    class Trace:
        def __init__(self, app, name):
            self.app, self.name = app, name

        async def __call__(self, scope, receive, send):
            events.append(self.name)
            await self.app(scope, receive, send)
            events.append(f"/{self.name}")

    app = App(middleware=[http.middleware(Trace, name="first")])
    app.add_middleware(Trace, name="second")
    app.add_middleware(CORSMiddleware, allow_origins=["https://client.test"], allow_methods=["PUT"])
    with TestClient(app) as client:
        assert client.get("/missing").status_code == 404
        assert events == ["first", "second", "/second", "/first"]
        response = client.options(
            "/test",
            headers={"Origin": "https://client.test", "Access-Control-Request-Method": "PUT"},
        )
        assert response.headers["access-control-allow-origin"] == "https://client.test"
    with pytest.raises(BuildError, match="frozen"):
        app.add_middleware(Trace)


def test_invalid_response_and_reserved_paths_fail_build():
    for path, code in [("/docs", 200), ("/a", 404), ("/b", 204)]:
        app = App()

        @app.get(path, status=code)
        def invalid() -> str:
            return "bad"

        with pytest.raises(BuildError):
            app.build()
