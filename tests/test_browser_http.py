from typing import Annotated

import pytest
from starlette.requests import Request

from mounted import App, BuildError, Context, Inject, http
from mounted.sdk import generate


class Denied(Exception):
    pass


def test_cookie_identity_precedes_input_and_cannot_be_forged():
    def verify(value):
        if value != "valid":
            raise Denied
        return "ada"

    app = App(
        plugins=[
            Context(Request),
            http.cookie_auth(
                str, "session", verify, error=http.error(Denied, status=401, code="denied")
            ),
        ]
    )

    @app.get("/me")
    def me(user: Inject[str], request: Inject[Request]) -> str:
        return user + request.url.path

    with app.test() as client:
        for cookie in ("", "session=bad"):
            response = client.get("/me?user=grace", headers={"cookie": cookie})
            assert response.status_code == 401
            assert "www-authenticate" not in response.headers
        client.cookies.set("session", "valid")
        assert client.get("/me?user=grace").status_code == 422
        assert client.get("/me").json() == "ada/me"
    doc = app.openapi()
    assert doc["paths"]["/me"]["get"]["security"] == [{"Cookie_session": []}]
    assert doc["components"]["securitySchemes"]["Cookie_session"] == {
        "type": "apiKey",
        "in": "cookie",
        "name": "session",
    }


def test_browser_redirect_multiple_cookies_and_private_callback():
    app = App()

    @app.get("/login", status=307)
    def login() -> http.Reply[None]:
        return http.Reply(
            None, {"Location": "/callback"}, cookies=("one=a; HttpOnly", "two=b; HttpOnly")
        )

    @app.get("/callback", include_in_schema=False, strict_query=False, media_type="text/html")
    def callback(state: str) -> bytes:
        return b"<p>Done</p>"

    @app.get("/broken", status=302)
    def missing_location() -> http.Reply[None]:
        return http.Reply(None)

    with app.test() as client:
        response = client.get("/login")
        assert response.status_code == 307 and response.content == b""
        assert response.headers.get_list("set-cookie") == ["one=a; HttpOnly", "two=b; HttpOnly"]
        assert client.get("/broken").status_code == 500
        callback_response = client.get("/callback?state=x&scope=y")
        assert callback_response.headers["content-type"].startswith("text/html")
        assert callback_response.content == b"<p>Done</p>"
        assert client.get("/callback?state=x&state=y").status_code == 422
    paths = app.openapi()["paths"]
    assert "/callback" not in paths
    redirect = paths["/login"]["get"]["responses"]["307"]
    assert "Location" in redirect["headers"] and "content" not in redirect


def test_file_limit_repeated_query_and_binary_sdk():
    app = App()

    @app.post("/upload", max_upload_bytes=3)
    def upload(file: http.Upload) -> int:
        return len(file.data)

    @app.get("/file", media_type="application/pdf", response_headers=["Content-Disposition"])
    def download(pages: Annotated[list[int], http.Query()]) -> http.Reply[bytes]:
        return http.Reply(bytes(pages), {"Content-Disposition": "attachment"})

    @app.get("/navigate", status=303)
    def navigate() -> http.Reply[None]:
        return http.Reply(None, {"Location": "/file"})

    spec = app.openapi()
    contract = spec["paths"]["/file"]["get"]
    assert contract["parameters"][0]["in"] == "query"
    assert "application/pdf" in contract["responses"]["200"]["content"]
    assert "Content-Disposition" in contract["responses"]["200"]["headers"]
    namespace = {}
    exec(generate(spec, "python"), namespace)
    assert "Promise<ArrayBuffer>" in generate(spec, "typescript")
    with app.test() as client:
        assert client.post("/upload", files={"file": ("a", b"1234")}).status_code == 422
        assert client.post("/upload", files={"file": ("a", b"123")}).json() == 3
        assert client.get("/file?pages=1&pages=x").status_code == 422
        assert namespace["Client"](client).download(pages=[1, 2]) == b"\x01\x02"


def test_invalid_browser_contracts_fail_before_startup():
    app = App()

    @app.get("/invalid", status=307)
    def invalid() -> dict:
        return {}

    with pytest.raises(BuildError, match="no body"):
        app.build()

    other = App()

    @other.get("/objects")
    def objects(items: Annotated[list[dict[str, int]], http.Query()]) -> int:
        return len(items)

    with pytest.raises(BuildError, match="repeated query"):
        other.build()
