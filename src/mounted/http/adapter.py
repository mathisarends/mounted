"""FastAPI owns routing. Mounted owns validation, invocation and public failures."""

from copy import deepcopy

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.routing import Match

from ..auth import Principal
from ..boundary import bearer_token
from ..declarations import Plugin
from ..ownership import resolve
from ..runtime import Runtime
from . import CookieAuth, Error, EventStream, Reply, Route, Stream, Upload
from .contract import EMPTY, FORBIDDEN, INTERNAL, INVALID, REDIRECTS, Contract, compile_routes
from .openapi import document


def problem(error: Error, headers=None, *, bearer=True):
    if error.status == 401 and bearer:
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
    token = (
        request.cookies.get(auth.name)
        if isinstance(auth, CookieAuth)
        else bearer_token(request.headers)
    )
    if not token:
        raise Rejected(auth.error)
    try:
        actor = await resolve(auth.verify(token))
    except auth.error.exception as exc:
        raise Rejected(auth.error) from exc
    if actor is None:
        raise Rejected(auth.error)
    return {auth.key: actor}


async def _upload(request: Request, name: str, limit: int):
    try:
        async with request.form(max_files=1, max_fields=0) as form:
            value = form.get(name)
            if not isinstance(value, UploadFile) or len(form) != 1:
                raise Rejected(INVALID)
            data = await value.read(limit + 1)
            if len(data) > limit:
                raise Rejected(INVALID)
            return Upload(value.filename or "", value.content_type, data)
    except HTTPException as exc:
        raise Rejected(INVALID) from exc


async def arguments(request: Request, contract: Contract) -> dict:
    upload = any(item.source == "file" for item in contract.inputs)
    body = b"" if upload else await request.body()
    query = request.query_params
    if contract.handler.recipe.strict_query and set(query) - {
        item.parameter.name for item in contract.inputs if item.source == "query"
    }:
        raise Rejected(INVALID)
    if body and not any(item.source == "body" for item in contract.inputs):
        raise Rejected(INVALID)
    result = {}
    try:
        for item in contract.inputs:
            name = item.parameter.name
            if item.source == "path":
                result[name] = item.codec.validate_python(request.path_params[name])
            elif item.source == "file":
                if item.required or request.headers.get("content-type") or await request.body():
                    result[name] = await _upload(
                        request, item.name, contract.handler.recipe.max_upload_bytes
                    )
            elif item.source in ("header", "cookie"):
                values = request.headers if item.source == "header" else request.cookies
                if item.name in values:
                    if item.source == "header" and len(request.headers.getlist(item.name)) != 1:
                        raise Rejected(INVALID)
                    result[name] = item.codec.validate_python(values[item.name])
                elif item.required:
                    raise Rejected(INVALID)
            elif item.source == "body":
                if body or item.required:
                    result[name] = item.codec.validate_json(body, extra="forbid")
            elif name in query and item.repeated:
                result[name] = item.codec.validate_python(query.getlist(name))
            elif name in query and len(query.getlist(name)) == 1:
                result[name] = item.codec.validate_python(query[name])
            elif item.required or name in query:
                raise Rejected(INVALID)
    except ValidationError as exc:
        raise Rejected(INVALID) from exc
    return result


def _response(contract: Contract, result, runtime, request, context) -> Response:
    content, headers = contract.render(result)
    if any(
        key.lower() in {"content-length", "content-type", "transfer-encoding"} for key in headers
    ):
        raise ValueError("Body framing is owned by the adapter")
    status = contract.handler.recipe.status
    if isinstance(content, Stream):

        async def chunks():
            async with runtime.connection():
                iterator = aiter(content.chunks)
                try:
                    async for chunk in iterator:
                        if isinstance(content, EventStream) and contract.auth:
                            try:
                                if await identity(request, contract) != context:
                                    return
                            except Rejected:
                                return
                        yield chunk
                finally:
                    if close := getattr(iterator, "aclose", None):
                        await close()

        if isinstance(content, EventStream):
            headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **headers}
        return StreamingResponse(
            chunks(),
            status_code=status,
            headers=headers,
            media_type=contract.media_type,
        )
    if status in EMPTY:
        response = Response(status_code=status, headers=headers)
        if status in REDIRECTS and not response.headers.get("location"):
            raise ValueError("A redirect requires a Location header")
    else:
        response = Response(
            content, status_code=status, headers=headers, media_type=contract.media_type
        )
        if contract.empty:
            response.body = b""
    return response


def endpoint(runtime: Runtime, contract: Contract):
    async def dispatch(request: Request):
        try:
            async with runtime.call(contract.handler) as call:
                context = await identity(request, contract)
                values = await arguments(request, contract)
                access = contract.handler.recipe.access
                if access.needs and not await access.allows(
                    contract.handler, context[Principal], values
                ):
                    raise Rejected(FORBIDDEN)
                try:
                    bindings = {**context, Request: request} if contract.request else context
                    value = await call.invoke(values, context=bindings)
                except Exception as exc:
                    for mapping in contract.handler.recipe.raises:
                        if isinstance(exc, mapping.exception):
                            raise Rejected(mapping) from exc
                    raise
                response = _response(contract, value, runtime, request, context)
                if isinstance(value, Reply):
                    for cookie in value.cookies:
                        if "\r" in cookie or "\n" in cookie:
                            raise ValueError("Invalid cookie")
                        response.headers.append("set-cookie", cookie)
                if request.method == "HEAD":
                    head = Response(status_code=response.status_code)
                    head.raw_headers = response.raw_headers
                    response = head
            return response
        except Rejected as exc:
            return problem(exc.error, bearer=not isinstance(contract.auth, CookieAuth))
        except Exception:
            return problem(INTERNAL)

    return dispatch


async def routing_error(request, exc: HTTPException):
    codes = {404: "not_found", 405: "method_not_allowed"}
    if exc.status_code == 405:
        allowed = {"OPTIONS"}
        for route in request.app.routes:
            if route.matches(request.scope)[0] == Match.PARTIAL:
                allowed.update(route.methods)
        headers = {"Allow": ", ".join(sorted(allowed))}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        return problem(Error(None, 405, codes[405]), headers)
    if exc.status_code in codes:
        return problem(Error(None, exc.status_code, codes[exc.status_code]), exc.headers)
    return problem(INTERNAL)


class Adapter:
    def __init__(self, runtime: Runtime, config):
        self.contracts = compile_routes(runtime, docs=config.docs)
        self._spec = document(self.contracts, title=config.title, version=config.version)
        self._api = FastAPI(
            docs_url="/docs" if config.docs else None,
            redoc_url="/redoc" if config.docs else None,
            title=config.title,
            version=config.version,
            redirect_slashes=False,
            middleware=[Middleware(m.factory, **m.options) for m in config.middleware],
        )
        self._api.openapi = self.openapi
        self._api.add_exception_handler(HTTPException, routing_error)
        methods = {(c.handler.recipe.method, c.handler.recipe.path) for c in self.contracts}
        for contract in self.contracts:
            route = contract.handler.recipe
            self._api.add_api_route(
                route.path,
                endpoint(runtime, contract),
                methods=["GET", "HEAD"]
                if route.method == "GET" and ("HEAD", route.path) not in methods
                else [route.method],
                operation_id=contract.handler.name,
            )

    def openapi(self):
        return deepcopy(self._spec)

    async def __call__(self, scope, receive, send):
        await self._api(scope, receive, send)


class HTTP(Plugin):
    protocol = "http"
    accepts = Route

    def __init__(self, title, version, docs, middleware):
        self.title = title
        self.version = version
        self.docs = docs
        self.middleware = middleware

    def transport(self, runtime: Runtime):
        return Adapter(runtime, self)
