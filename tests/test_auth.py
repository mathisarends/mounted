import json
import secrets
from time import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.websockets import WebSocketDisconnect

from mounted import App, BuildError, Inject, Plugin, Service, http
from mounted.auth import JWT, LoginRequired, Policy, Principal, role
from mounted.inspection import inspect_app
from mounted.rpc import RPC, rpc

KEY = secrets.token_hex(32)
ISSUER = "https://issuer.example"
AUDIENCE = "mounted-tests"


def token(*, key=KEY, algorithm="HS256", omit=(), **claims):
    data = {"iss": ISSUER, "aud": AUDIENCE, "sub": "42", "exp": int(time()) + 600, **claims}
    for name in omit:
        data.pop(name)
    return jwt.encode(data, key, algorithm=algorithm)


def headers(value):
    return {"Authorization": f"Bearer {value}"}


def verifier():
    return JWT(key=KEY, algorithm="HS256", issuer=ISSUER, audience=AUDIENCE)


def test_required_claims_invalid_tokens_and_explicit_algorithms():
    app = App(plugins=[verifier()])

    @app.get("/me")
    def me(user: Inject[Principal]) -> str:
        return user.subject

    invalid = [
        "malformed",
        token(key=secrets.token_hex(32)),
        token(algorithm="HS384"),
        token(iss="other"),
        token(aud="other"),
        token(exp=100),
        token(nbf=int(time()) + 600),
        token(permissions="not-a-list"),
        token(roles=[1]),
        token(scope=["write"]),
        token(sub=""),
        token(sub=123),
        token(exp="never"),
        token(exp=True),
        *(token(omit=[name]) for name in ["sub", "exp", "iss", "aud"]),
    ]
    with app.test() as client:
        for bad in invalid:
            response = client.get("/me", headers=headers(bad))
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.json()["code"] == "login_required"
            assert bad not in response.text
        assert client.get("/me", headers=headers(token())).json() == "42"
    assert KEY not in inspect_app(app) + json.dumps(app.openapi())
    with pytest.raises(ValueError):
        JWT(key="short", algorithm="HS256", issuer=ISSUER, audience=AUDIENCE)
    with pytest.raises(ValueError):
        JWT(key=KEY, algorithm="none", issuer=ISSUER, audience=AUDIENCE)


def test_rsa_verification_and_claim_mapping():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    auth = JWT(key=public, algorithm="RS256", issuer=ISSUER, audience=AUDIENCE)
    value = token(
        key=key, algorithm="RS256", permissions=["edit"], scope="read list", roles=["user"]
    )
    assert auth.verify(value) == Principal(
        "42", frozenset({"read", "list", "edit"}), frozenset({"user"})
    )
    with pytest.raises(LoginRequired):
        auth.verify(token())
    with pytest.raises(ValueError):
        JWT(key=public, algorithm="HS256", issuer=ISSUER, audience=AUDIENCE)


def test_policy_runs_after_validation_and_before_activation():
    events = []

    class Store:
        def __init__(self):
            events.append("open")

    async def own(user, args):
        events.append(args["account"])
        return str(args["account"]) == user.subject

    app = App(plugins=[verifier(), Service(Store, scope="call")])

    @app.delete(
        "/accounts/{account}",
        status=204,
        permissions=["edit", "delete"],
        policies=[role("admin"), Policy("own", own)],
    )
    def remove(account: int, store: Inject[Store]) -> None:
        events.append("removed")

    valid = token(scope="edit delete", roles=["admin"])
    path = "/accounts/42"
    with app.test() as client:
        assert client.delete(path).status_code == 401
        assert client.delete("/accounts/bad", headers=headers(valid)).status_code == 422
        for rejected in [token(roles=["admin"], scope="edit"), token(scope="edit delete")]:
            result = client.delete(path, headers=headers(rejected))
            assert result.status_code == 403 and result.json()["code"] == "forbidden"
        assert not events
        assert client.delete("/accounts/43", headers=headers(valid)).status_code == 403
        assert events == [43]
        assert client.delete(path, headers=headers(valid)).status_code == 204
        assert events == [43, 42, "open", "removed"]
    operation = app.openapi()["paths"]["/accounts/{account}"]["delete"]
    assert operation["security"] == [{"JWT": []}]
    assert operation["x-permissions"] == ["edit", "delete"]
    assert operation["x-policies"] == ["role:admin", "own"]
    assert {"401", "403"} <= operation["responses"].keys()
    assert "role:admin" in inspect_app(app, "remove")


def test_only_verified_principals_can_satisfy_policy_dependencies():
    def read() -> str:
        return "ok"

    def unverified() -> Principal:
        return Principal("x")

    for plugins in [[], [Service(Principal, unverified)]]:
        app = App(plugins=plugins)
        app.get("/", permissions=["read"])(read)
        with pytest.raises(BuildError):
            app.build()


def test_rpc_permissions_are_independent_of_http():
    auth = verifier()

    class Feature(Plugin):
        @http.get("/read", permissions=["http:read"])
        def read(self) -> str:
            return "visible"

        @rpc.method("read", permissions=["rpc:read"], policies=[role("reader")])
        def rpc_read(self, user: Inject[Principal]) -> str:
            return user.subject

    app = App(
        plugins=[
            auth,
            RPC("/rpc", identity=Principal, verify=auth.verify, denied=LoginRequired),
            Feature(),
        ]
    )
    http_only = headers(token(scope="http:read", roles=["reader"]))
    rpc_only = headers(token(scope="rpc:read", roles=["reader"]))
    with app.test() as client:
        assert client.get("/read", headers=http_only).status_code == 200
        assert client.get("/read", headers=rpc_only).status_code == 403
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/rpc", headers=headers("bad")),
        ):
            pytest.fail("invalid token")
        for credentials, result in [
            (http_only, {"error": {"code": "forbidden"}}),
            (rpc_only, {"result": "42"}),
        ]:
            with client.websocket_connect("/rpc", headers=credentials) as socket:
                socket.send_json({"id": 1, "method": "read", "params": {}})
                assert socket.receive_json() == {"id": 1, **result}
