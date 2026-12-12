"""Public declaration vocabulary. No discovery, service construction or transports."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, Self, overload

type Lifetime = Literal["app", "call"]
type Inject[T] = Annotated[T, "mounted.inject"]


@dataclass(frozen=True, slots=True)
class Service:
    key: type
    factory: Callable | None = None
    scope: Lifetime = "app"


@dataclass(frozen=True, slots=True)
class Context:
    """A trusted value supplied by an integration for one call."""

    key: type


class _Field[T]:
    def __init__(self, key: type[T]):
        self.key = key

    def __set_name__(self, owner: type, name: str):
        self.name = name

    @overload
    def __get__(self, instance: None, owner: type) -> Self: ...

    @overload
    def __get__(self, instance: object, owner: type) -> T: ...

    def __get__(self, instance, owner):
        if instance is None:
            return self
        if instance._bindings is None:
            raise RuntimeError(f"{owner.__name__}.{self.name} requires a live activation")
        return instance._bindings[self.name]

    def __set__(self, instance, value):
        raise AttributeError(f"{self.name} is a read-only dependency")


def needs[T](key: type[T]) -> _Field[T]:
    return _Field(key)


class Plugin:
    scope: ClassVar[Lifetime] = "app"
    protocol: ClassVar[str | None] = None
    accepts: ClassVar[type | None] = None
    services: tuple[Service | Context, ...] = ()
    plugins: tuple["Plugin", ...] = ()
    _bindings: dict[str, Any] | None = None

    def __init_subclass__(cls, *, scope: Lifetime | None = None, **kwargs):
        super().__init_subclass__(**kwargs)
        if isinstance(vars(cls).get("scope"), _Field):
            raise TypeError(
                "scope is reserved for the plugin lifetime. Rename the dependency field"
            )
        if scope is not None:
            cls.scope = scope


def registration[F: Callable](recipe: object) -> Callable[[F], F]:
    """Attach a frozen recipe without wrapping the callable or changing its signature."""

    def declare(function: F) -> F:
        vars(function)["__mounted__"] = (*getattr(function, "__mounted__", ()), recipe)
        return function

    return declare
