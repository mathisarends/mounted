from dataclasses import dataclass
from typing import Protocol

import pytest

from mounted import BuildError, Context, Inject, Plugin, Service, build, needs, registration


@dataclass(frozen=True)
class Method:
    name: str


class Transport(Plugin):
    accepts = Method


class Port(Protocol):
    def load(self) -> str: ...


class Store:
    def __init__(self):
        raise AssertionError("build must stay offline")


class UseCase:
    def __init__(self, port: Port):
        self.port = port


class Feature(Plugin, scope="call"):
    service = needs(UseCase)

    @registration(Method("read"))
    def get(self, task: int, actor: Inject[str]) -> str:
        return actor

    def hidden(self):
        pass


class Group(Plugin):
    plugins = (Feature(),)
    services = (Service(UseCase, scope="call"), Context(str))


def test_unbound_declarations_and_dependency_order():
    declarations = [Group(), Transport(), Service(Port, Store)]
    plan = build(declarations)
    (handler,) = plan.handlers_for(Method)
    assert handler.function is Feature.get
    assert handler.owner == "Group > Feature.get"
    assert tuple(handler.signature.parameters) == ("task",)
    assert handler.injected == (("actor", str),)
    assert [n.declaration.key for n in plan.dependencies(handler)] == [str, Port, UseCase]
    assert plan.nodes[0].declaration is not build(declarations).nodes[0].declaration
    with pytest.raises(RuntimeError):
        _ = Group.plugins[0].service


def test_transitive_failure_includes_actionable_path():
    with pytest.raises(BuildError) as error:
        build([Transport(), Group()])
    assert "Group > Feature.get -> UseCase -> Port" in str(error.value)
    assert "test_graph.py:" in error.value.location
    assert "Bind Service(Port" in error.value.repair


def test_bad_lifetime_names_field_and_scopes():
    class Consumer(Plugin):
        repository = needs(Port)

    with pytest.raises(BuildError, match=r"Consumer.repository \(app\) retains Port \(call\)"):
        build([Consumer(), Service(Port, Store, scope="call")])


def make_port(service: UseCase) -> Port:
    raise AssertionError


@pytest.mark.parametrize(
    ("items", "code"),
    [
        ([Service(UseCase), Service(Port, make_port)], "cycle"),
        ([Service(Port, Store), Service(Port, make_port)], "duplicate"),
        ([Service(Port, make_port), Service(Port, Store)], "duplicate"),
        ([Service(Port)], "abstract"),
        ([Service(Port, lambda: Store())], "factory"),
        ([Feature()], "integration"),
        ([Transport(), Feature(), Feature()], "name"),
        ([Transport(), Transport()], "integration"),
    ],
)
def test_rejects_bad_graph(items, code):
    with pytest.raises(BuildError) as error:
        build(items)
    assert error.value.code == code


def test_dependency_cycle_in_nested_plugins():
    group = Plugin()
    group.plugins = (group,)
    with pytest.raises(BuildError, match="Recursive"):
        build([group])
