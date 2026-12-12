"""FastAPI owns routing. Mounted owns validation, invocation and public failures."""

from copy import deepcopy

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from ..declarations import Plugin
from ..ownership import resolve
from ..runtime import Runtime
from . import Error, Route
from .contract import INTERNAL, INVALID, Contract, compile_routes
from .openapi import document


def problem(error: Error, headers=None):
    if error.status == 401:
        headers = {"WWW-Authenticate": "Bearer"}
    return JSONResponse(
        error.problem(),
        status_code=error.status,
        media_type="application/problem+json",
        headers=headers,
    )


class Rejected(Exception):
    def __init__(self, error):
        self.error = error


async def identity(request: Request, contract: Contract) -> dict:
    auth = contract.auth
    if not auth:
        return {}
    values = request.headers.getlist("authorization")
    scheme, _, token = values[0].partition(" ") if len(values) == 1 else ("", "", "")
    if scheme.lower() != "bearer" or not token or any(char.isspace() for char in token):
        raise Rejected(auth.error)
    try:
        actor = await resolve(auth.verify(token))
    except auth.error.exception as exc:
        raise Rejected(auth.error) from exc
    if actor is None:
        raise Rejected(auth.error)
    return {auth.key: actor}


async def arguments(request: Request, contract: Contract) -> dict:
    body = await request.body()
    query = request.query_params
    if set(query) - {item.parameter.name for item in contract.inputs if item.source == "query"}:
        raise Rejected(INVALID)
    if body and not any(item.source == "body" for item in contract.inputs):
        raise Rejected(INVALID)
    result = {}
    try:
        for item in contract.inputs:
            name = item.parameter.name
            if item.source == "path":
                result[name] = item.codec.validate_python(request.path_params[name])
            elif item.source == "body":
                if body or item.required:
                    result[name] = item.codec.validate_json(body, extra="forbid")
            elif name in query and len(query.getlist(name)) == 1:
                result[name] = item.codec.validate_python(query[name])
            elif item.required or name in query:
                raise Rejected(INVALID)
    except ValidationError as exc:
        raise Rejected(INVALID) from exc
    return result


def endpoint(runtime: Runtime, contract: Contract):
    async def dispatch(request: Request):
        try:
            async with runtime.call(contract.handler) as call:
                context = await identity(request, contract)
                values = await arguments(request, contract)
                try:
                    value = await call.invoke(values, context=context)
                except Exception as exc:
                    for mapping in contract.handler.recipe.raises:
                        if isinstance(exc, mapping.exception):
                            raise Rejected(mapping) from exc
                    raise
                response = Response(contract.render(value), media_type="application/json")
            return response
        except Rejected as exc:
            return problem(exc.error)
        except Exception:
            return problem(INTERNAL)

    return dispatch


async def routing_error(request, exc: HTTPException):
    codes = {404: "not_found", 405: "method_not_allowed"}
    if exc.status_code in codes:
        return problem(Error(None, exc.status_code, codes[exc.status_code]), exc.headers)
    return problem(INTERNAL)


class Adapter:
    def __init__(self, runtime: Runtime):
        self.contracts = compile_routes(runtime)
        self._spec = document(self.contracts)
        self._api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
        self._api.add_exception_handler(HTTPException, routing_error)
        self._api.add_api_route("/openapi.json", self.openapi, methods=["GET"])
        for contract in self.contracts:
            route = contract.handler.recipe
            self._api.add_api_route(
                route.path,
                endpoint(runtime, contract),
                methods=[route.method],
                operation_id=contract.handler.name,
            )

    def openapi(self):
        return deepcopy(self._spec)

    async def __call__(self, scope, receive, send):
        await self._api(scope, receive, send)


class HTTP(Plugin):
    protocol = "http"
    accepts = Route

    def transport(self, runtime: Runtime):
        return Adapter(runtime)
