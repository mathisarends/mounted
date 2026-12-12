"""An out-of-tree integration. Only imports the published Mounted interface."""

from dataclasses import dataclass

import pytest

from mounted import Context, Inject, Plugin, Runtime, build, registration


@dataclass(frozen=True)
class Message:
    name: str
    needs: tuple[type, ...] = (str,)


async def test_subscription_lives_exactly_as_long_as_the_runtime():
    subscriptions = {}

    class Inbox(Plugin):
        accepts = Message
        services = (Context(str),)

        def setup(self, scope):
            for handler in scope.runtime.plan.handlers_for(Message):
                self.subscribe(scope, handler)

        def subscribe(self, scope, handler):
            async def receive(identity, **payload):
                async with scope.runtime.call(handler) as call:
                    return await call.invoke(payload, context={str: identity})

            subscriptions[handler.name] = receive
            scope.effect(lambda: subscriptions.pop(handler.name))

    class Greeter(Plugin):
        @registration(Message("welcome"))
        def greet(self, greeting: str, user: Inject[str]):
            return f"{greeting} {user}"

    async with Runtime(build([Greeter(), Inbox()])):
        assert await subscriptions["welcome"]("Alice", greeting="Hi") == "Hi Alice"
        with pytest.raises(TypeError):
            await subscriptions["welcome"]("Alice", greeting="Hi", user="Eve")
    assert not subscriptions
