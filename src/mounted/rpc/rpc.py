"""Explicit method declarations for the optional WebSocket transport."""

from collections.abc import Iterable
from dataclasses import dataclass

from .. import registration
from ..auth import Access, Policy
from .channel import Namespace as namespace


@dataclass(frozen=True)
class Error:
    exception: type[Exception]
    code: str


@dataclass(frozen=True)
class Method:
    name: str
    raises: tuple[Error, ...]
    access: Access = Access()

    @property
    def needs(self):
        return self.access.needs


def error(exception: type[Exception], *, code: str):
    return Error(exception, code)


def method(
    name: str,
    *,
    raises: Iterable[Error] = (),
    permissions: Iterable[str] = (),
    policies: Iterable[Policy] = (),
):
    return registration(Method(name, tuple(raises), Access.from_options(permissions, policies)))


__all__ = ["namespace", "error", "method", "Error", "Method"]
