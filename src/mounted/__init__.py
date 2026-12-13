from typing import TYPE_CHECKING

from . import http
from .declarations import Context, Inject, Plugin, Service, needs, registration
from .graph import BuildError, Handler, Plan, build, is_stream
from .runtime import (
    Call,
    CallFinished,
    Connection,
    Runtime,
    Scope,
    Started,
    Stopping,
    Unavailable,
    UnitOfWork,
    hook,
)

if TYPE_CHECKING:
    from .app import App


def __getattr__(name):
    if name == "App":
        from .app import App

        return App
    raise AttributeError(name)


__all__ = [
    "App",
    "http",
    "BuildError",
    "Call",
    "CallFinished",
    "Connection",
    "Context",
    "Handler",
    "Inject",
    "Plan",
    "Plugin",
    "Runtime",
    "Scope",
    "Service",
    "Started",
    "Stopping",
    "Unavailable",
    "UnitOfWork",
    "build",
    "hook",
    "is_stream",
    "needs",
    "registration",
]
