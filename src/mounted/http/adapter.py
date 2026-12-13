"""FastAPI owns routing. Mounted owns validation, invocation and public failures."""

from contextlib import contextmanager
from copy import deepcopy

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection
from starlette.routing import Match

from ..auth import Principal
from ..boundary import bearer_token
from ..declarations import Plugin
from ..graph import BuildError, Handler, is_stream
from ..ownership import resolve
from ..runtime import Runtime
from . import Bearer, CookieAuth, Error, EventStream, Reply, Route, Stream, Upload
from .contract import (
    EMPTY,
    FORBIDDEN,
    INTERNAL,
    INVALID,
    REDIRECTS,
    Contract,
    Input,
    compile_routes,
)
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


async def identity(connection: HTTPConnection, auth: Bearer | CookieAuth | None) -> dict:
    if not auth:
        return {}
    token = (
        connection.cookies.get(auth.name)
        if isinstance(auth, CookieAuth)
        else bearer_token(connection.headers)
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


def scalars(connection: HTTPConnection, inputs: tuple[Input, ...], *, strict_query: bool) -> dict:
    """Bind path, query, header and cookie inputs. Absent values keep their declared default."""
    query = connection.query_params
    if strict_query and set(query) - {
        item.parameter.name for item in inputs if item.source == "query"
    }:
        raise Rejected(INVALID)
    result = {}
    try:
        for item in inputs:
            name = item.parameter.name
            if item.source == "path":
                result[name] = item.codec.validate_python(connection.path_params[name])
            elif item.source in ("header", "cookie"):
                values = connection.headers if item.source == "header" else connection.cookies
                if item.name in values:
                    if item.source == "header" and len(connection.headers.getlist(item.name)) != 1:
                        raise Rejected(INVALID)
                    result[name] = item.codec.validate_python(values[item.name])
                elif item.required:
                    raise Rejected(INVALID)
            elif item.source == "query":
                if name in query and item.repeated:
                    result[name] = item.codec.validate_python(query.getlist(name))
                elif name in query and len(query.getlist(name)) == 1:
                    result[name] = item.codec.validate_python(query[name])
                elif item.required or name in query:
                    raise Rejected(INVALID)
    except ValidationError as exc:
        raise Rejected(INVALID) from exc
    return result


async def arguments(request: Request, contract: Contract) -> dict:
    content = next((i for i in contract.inputs if i.source in ("body", "file")), None)
    body = b"" if content and content.source == "file" else await request.body()
    if body and content is None:
        raise Rejected(INVALID)
    result = scalars(request, contract.inputs, strict_query=contract.handler.recipe.strict_query)
    if content is None:
        return result
    name = content.parameter.name
    if content.source == "file":
        if content.required or request.headers.get("content-type") or await request.body():
            limit = contract.handler.recipe.max_upload_bytes
            result[name] = await _upload(request, content.name, limit)
    elif body or content.required:
        try:
            result[name] = content.codec.validate_json(body, extra="forbid")
        except ValidationError as exc:
            raise Rejected(INVALID) from exc
    return result


async def authorize(handler: Handler, context: dict, values: dict):
    access = handler.recipe.access
    if access.needs and not await access.allows(handler, context[Principal], values):
        raise Rejected(FORBIDDEN)


@contextmanager
def public_errors(handler: Handler):
    """Translate the exceptions a handler declares. Everything else stays unexpected."""
    try:
        yield
    except Exception as exc:
        for mapping in handler.recipe.raises:
            if isinstance(exc, mapping.exception):
                raise Rejected(mapping) from exc
        raise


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
                                if await identity(request, contract.auth) != context:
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
                context = await identity(request, contract.auth)
                values = await arguments(request, contract)
                await authorize(contract.handler, context, values)
                bindings = {**context, Request: request} if contract.request else context
                with public_errors(contract.handler):
                    value = await call.invoke(values, context=bindings)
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
        owners = {n.declaration.accepts: n.declaration for n in runtime.plan.plugins}
        for contract in self.contracts:
            route = contract.handler.recipe
            owner = owners[type(route)]
            if not hasattr(owner, "endpoint"):
                raise BuildError(
                    "integration",
                    contract.handler.owner,
                    type(owner),
                    f"No HTTP endpoint for {type(route).__name__}",
                    "Implement endpoint(runtime, contract) on the accepting plugin",
                )
            implicit_head = route.method == "GET" and not is_stream(contract.handler)
            self._api.add_api_route(
                route.path,
                owner.endpoint(runtime, contract),
                methods=["GET", "HEAD"]
                if implicit_head and ("HEAD", route.path) not in methods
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

    def endpoint(self, runtime: Runtime, contract: Contract):
        return endpoint(runtime, contract)
