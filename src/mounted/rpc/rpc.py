"""Explicit method declarations for the optional WebSocket transport."""

from collections.abc import Iterable
from dataclasses import dataclass

from .. import registration


@dataclass(frozen=True)
class Error:
    exception: type[Exception]
    code: str


@dataclass(frozen=True)
class Method:
    name: str
    raises: tuple[Error, ...]


def error(exception: type[Exception], *, code: str):
    return Error(exception, code)


def method(name: str, *, raises: Iterable[Error] = ()):
    return registration(Method(name, tuple(raises)))
