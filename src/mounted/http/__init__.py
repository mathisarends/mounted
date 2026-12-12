"""Public HTTP recipes. The integration itself lives in adapter.py."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from ..declarations import Context, registration


@dataclass(frozen=True)
class Error:
    exception: type[Exception] | None
    status: int
    code: str

    @property
    def title(self):
        return self.code.replace("_", " ").capitalize()

    def problem(self):
        return {
            "type": f"urn:mounted:problem:{self.code}",
            "title": self.title,
            "status": self.status,
            "code": self.code,
        }


def error(exception: type[Exception], *, status: int, code: str) -> Error:
    return Error(exception, status, code)


@dataclass(frozen=True)
class Bearer(Context):
    verify: Callable
    error: Error


def bearer(key: type, verify: Callable, *, error: Error) -> Bearer:
    """Declare one trusted value from a sync or async bearer-token verifier."""
    return Bearer(key, verify, error)


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    name: str | None = None
    raises: tuple[Error, ...] = ()


def get(path: str, *, name: str | None = None, raises: Iterable[Error] = ()):
    return registration(Route("GET", path, name, tuple(raises)))


def post(path: str, *, name: str | None = None, raises: Iterable[Error] = ()):
    return registration(Route("POST", path, name, tuple(raises)))
