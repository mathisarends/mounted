"""Fixed local demo credentials. Replace with a real token verifier in production."""

from dataclasses import dataclass
from uuid import UUID

from mounted import Plugin, http


@dataclass(frozen=True, slots=True)
class Actor:
    user_id: UUID


ALICE = Actor(UUID(int=101))
BOB = Actor(UUID(int=102))


class LoginRequired(Exception):
    pass


async def verify(token: str) -> Actor:
    if token == "demo-alice":
        return ALICE
    if token == "demo-bob":
        return BOB
    raise LoginRequired


class Authentication(Plugin):
    services = (
        http.bearer(
            Actor, verify, error=http.error(LoginRequired, status=401, code="login_required")
        ),
    )
