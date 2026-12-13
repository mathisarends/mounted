"""Public HTTP recipes. The integration itself lives in adapter.py."""

from collections.abc import AsyncIterable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partialmethod
from typing import get_args, get_origin

from ..auth import Access, Policy
from ..declarations import Context, registration


@dataclass(frozen=True)
class Error:
    exception: type[Exception] | None
    status: int
    code: str
    label: str | None = None
    type_base: str = "urn:mounted:problem:"

    @property
    def title(self):
        return self.label or self.code.replace("_", " ").capitalize()

    def problem(self):
        return {
            "type": f"{self.type_base}{self.code}",
            "title": self.title,
            "status": self.status,
            "code": self.code,
        }


def error(
    exception: type[Exception],
    *,
    status: int,
    code: str,
    title: str | None = None,
    type_base: str = "urn:mounted:problem:",
) -> Error:
    """The type URI is the supplied prefix followed by the stable code."""
    return Error(exception, status, code, title, type_base)


@dataclass(frozen=True)
class Bearer(Context):
    verify: Callable
    error: Error
    bearer_format: str | None = None


@dataclass(frozen=True)
class CookieAuth(Context):
    name: str
    verify: Callable
    error: Error


def cookie_auth(key: type, name: str, verify: Callable, *, error: Error) -> CookieAuth:
    """Verify one named cookie before binding any public arguments."""
    return CookieAuth(key, name, verify, error)


def bearer(
    key: type, verify: Callable, *, error: Error, bearer_format: str | None = None
) -> Bearer:
    """Declare one trusted value from a sync or async bearer-token verifier."""
    return Bearer(key, verify, error, bearer_format)


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    name: str | None = None
    raises: tuple[Error, ...] = ()
    status: int = 200
    summary: str | None = None
    description: str | None = None
    tags: tuple[str, ...] = ()
    access: Access = Access()
    media_type: str | None = None
    response_headers: tuple[str, ...] = ()
    include_in_schema: bool = True
    strict_query: bool = True
    max_upload_bytes: int = 8 * 1024 * 1024

    @property
    def needs(self):
        return self.access.needs

    def payload(self, annotation):
        """The public type inside the declared result."""
        return get_args(annotation)[0] if get_origin(annotation) is Reply else annotation

    def media(self, schema: dict) -> dict:
        """The OpenAPI media object describing that type."""
        return {"schema": schema}


@dataclass(frozen=True)
class Header:
    name: str | None = None


@dataclass(frozen=True)
class Cookie:
    name: str | None = None


@dataclass(frozen=True)
class Query:
    """Bind repeated query keys to a collection of scalars."""


@dataclass(frozen=True)
class Upload:
    filename: str
    content_type: str | None
    data: bytes


@dataclass(frozen=True)
class Reply[T]:
    body: T
    headers: Mapping[str, str] = field(default_factory=dict)
    cookies: tuple[str, ...] = ()


@dataclass(frozen=True)
class Stream:
    chunks: AsyncIterable[bytes]


class EventStream(Stream):
    """A stream of UTF-8 server-sent event frames."""


@dataclass(frozen=True)
class Middleware:
    factory: Callable
    options: Mapping[str, object]


def middleware(factory: Callable, **options) -> Middleware:
    """An ASGI middleware class or factory, instantiated once per app."""
    return Middleware(factory, options)


class Routes:
    def _declare(self, recipe: Route):
        return registration(recipe)

    def route(
        self,
        method: str,
        path: str,
        *,
        name: str | None = None,
        raises: Iterable[Error] = (),
        status: int = 200,
        summary: str | None = None,
        description: str | None = None,
        tags: Iterable[str] = (),
        permissions: Iterable[str] = (),
        policies: Iterable[Policy] = (),
        media_type: str | None = None,
        response_headers: Iterable[str] = (),
        include_in_schema: bool = True,
        strict_query: bool = True,
        max_upload_bytes: int = 8 * 1024 * 1024,
    ):
        return self._declare(
            Route(
                method.upper(),
                path,
                name,
                tuple(raises),
                status,
                summary,
                description,
                tuple(tags),
                Access.from_options(permissions, policies),
                media_type,
                tuple(response_headers),
                include_in_schema,
                strict_query,
                max_upload_bytes,
            )
        )

    get = partialmethod(route, "GET")
    post = partialmethod(route, "POST")
    put = partialmethod(route, "PUT")
    patch = partialmethod(route, "PATCH")
    delete = partialmethod(route, "DELETE")
    head = partialmethod(route, "HEAD")
    options = partialmethod(route, "OPTIONS")


_routes = Routes()
route = _routes.route
get = _routes.get
post = _routes.post
put = _routes.put
patch = _routes.patch
delete = _routes.delete
head = _routes.head
options = _routes.options


class Group(Routes):
    def __init__(self, prefix: str, *, tags: Iterable[str] = (), raises: Iterable[Error] = ()):
        if not prefix.startswith("/") or prefix.endswith("/"):
            raise ValueError("Use an absolute prefix without a trailing slash")
        self.prefix = prefix
        self.tags = tuple(tags)
        self.raises = tuple(raises)

    def group(
        self, suffix: str = "", *, tags: Iterable[str] = (), raises: Iterable[Error] = ()
    ) -> "Group":
        if suffix and not suffix.startswith("/"):
            raise ValueError("Use an empty suffix or start with /")
        return Group(self.prefix + suffix, tags=(*self.tags, *tags), raises=(*self.raises, *raises))

    def _declare(self, recipe):
        if recipe.path and not recipe.path.startswith("/"):
            raise ValueError("Use an empty suffix or start with /")
        return registration(
            replace(
                recipe,
                path=self.prefix + recipe.path,
                tags=tuple(dict.fromkeys((*self.tags, *recipe.tags))),
                raises=tuple(dict.fromkeys((*self.raises, *recipe.raises))),
            )
        )


def group(prefix: str, *, tags: Iterable[str] = (), raises: Iterable[Error] = ()) -> Group:
    return Group(prefix, tags=tags, raises=raises)
