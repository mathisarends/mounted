"""Verified identities and explicit authorization rules shared by HTTP and RPC."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from .declarations import Plugin
from .graph import Handler
from .ownership import resolve


class LoginRequired(Exception):
    """The verifier rejected the supplied credentials."""


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    permissions: frozenset[str] = frozenset()
    roles: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Policy:
    """A named predicate over the principal and validated public arguments."""

    name: str
    check: Callable[[Principal, Mapping[str, Any]], bool | Awaitable[bool]]


def role(name: str) -> Policy:
    return Policy(f"role:{name}", lambda user, _: name in user.roles)


@dataclass(frozen=True)
class Access:
    permissions: tuple[str, ...] = ()
    policies: tuple[Policy, ...] = ()

    @classmethod
    def from_options(cls, permissions, policies):
        names = (permissions,) if isinstance(permissions, str) else tuple(permissions)
        return cls(names, tuple(policies))

    @property
    def needs(self) -> tuple[type, ...]:
        return (Principal,) if self.permissions or self.policies else ()

    def validate(self, handler: Handler, identity: type | None):
        if not self.needs:
            return
        if identity is not Principal:
            raise handler.error(
                "auth.identity",
                "Authorization requires a verified Principal",
                "Install JWT or a bearer verifier providing Principal",
            )
        if any(not isinstance(p, str) or not p.strip() for p in self.permissions):
            raise handler.error(
                "auth.permission", "Invalid permission", "Use nonempty permission names"
            )
        if any(
            not isinstance(p, Policy) or not p.name or not callable(p.check) for p in self.policies
        ):
            raise handler.error(
                "auth.policy", "Invalid policy", "Declare a named Policy with a predicate"
            )

    async def allows(self, handler: Handler, principal: Principal, arguments: dict) -> bool:
        if not isinstance(principal, Principal):
            return False
        if not principal.permissions.issuperset(self.permissions):
            return False
        bound = handler.signature.bind(**arguments)
        bound.apply_defaults()
        public = MappingProxyType(bound.arguments)
        for policy in self.policies:
            if await resolve(policy.check(principal, public)) is not True:
                return False
        return True


def _names(claims, key):
    values = claims.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise LoginRequired
    return frozenset(values)


class JWT(Plugin):
    """Verify access tokens using a configured key, issuer, audience and algorithm."""

    def __init__(
        self,
        *,
        key: str | bytes,
        algorithm: Literal["HS256", "RS256"],
        issuer: str,
        audience: str,
    ):
        from importlib.util import find_spec

        from . import http

        if find_spec("jwt") is None:
            raise ImportError("Install mounted[auth] to enable JWT verification")
        if (
            not isinstance(issuer, str)
            or not issuer.strip()
            or not isinstance(audience, str)
            or not audience.strip()
        ):
            raise ValueError("Provide a nonempty JWT issuer and audience")
        material = key.encode() if isinstance(key, str) else key
        if algorithm == "HS256":
            if len(material) < 32 or b"-----BEGIN" in material or material.startswith(b"ssh-"):
                raise ValueError("HS256 requires a symmetric key of at least 32 bytes")
        elif algorithm == "RS256":
            from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            public = load_pem_public_key(material)
            if not isinstance(public, RSAPublicKey) or public.key_size < 2048:
                raise ValueError("RS256 requires an RSA public key of at least 2048 bits")
        else:
            raise ValueError("Choose HS256 or RS256")

        self._key = material
        self.algorithm = algorithm
        self.issuer = issuer
        self.audience = audience
        self.services = (
            http.bearer(
                Principal,
                self.verify,
                error=http.error(LoginRequired, status=401, code="login_required"),
                bearer_format="JWT",
            ),
        )

    def verify(self, token: str) -> Principal:
        import jwt

        try:
            claims = jwt.decode(
                token,
                self._key,
                algorithms=[self.algorithm],
                issuer=self.issuer,
                audience=self.audience,
                options={"require": ["iss", "aud", "exp", "sub"]},
            )
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError) as exc:
            raise LoginRequired from exc
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.strip():
            raise LoginRequired
        if any(type(claims[key]) is not int for key in ("exp", "nbf", "iat") if key in claims):
            raise LoginRequired
        scope = claims.get("scope", "")
        if not isinstance(scope, str):
            raise LoginRequired
        permissions = _names(claims, "permissions").union(scope.split())
        return Principal(subject, permissions, _names(claims, "roles"))
