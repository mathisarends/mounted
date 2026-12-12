"""SQLAlchemy sessions for atomic calls and short, independent operations."""

import inspect
from collections.abc import Callable
from pathlib import Path
from typing import get_type_hints

from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from . import Call, Handler, Plugin, Scope, Service, needs


class _Pool:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    def setup(self, scope: Scope):
        scope.effect(self.engine.dispose)


def _engine(pool: _Pool) -> AsyncEngine:
    return pool.engine


class Transactions:
    """Open an independent transaction with 'async with transactions() as db'."""

    def __init__(self, engine: AsyncEngine, per_operation: Callable[[Handler], bool] | None = None):
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.per_operation = per_operation

    def __call__(self):
        return self.sessions.begin()


class SQLAlchemyUnitOfWork:
    """For finite calls all repositories share one commit after serialization."""

    def __init__(self, transactions: Transactions):
        self.transactions = transactions
        self._session = None

    async def setup(self, scope: Call):
        predicate = self.transactions.per_operation
        if predicate and predicate(scope.handler):
            return
        self._session = self.transactions.sessions()
        scope.effect(self.session.close)
        scope.participate(self)
        await self.session.begin()

    @property
    def session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("Use a repository or Transactions inside a per-operation call")
        return self._session

    async def commit(self):
        await self.session.commit()

    async def rollback(self):
        await self.session.rollback()


def _session(unit: SQLAlchemyUnitOfWork) -> AsyncSession:
    return unit.session


class _Operations:
    def __init__(self, transactions, implementation, field, dependencies):
        self._transactions = transactions
        self._implementation = implementation
        self._field = field
        self._dependencies = dependencies

    def __getattr__(self, name):
        if name.startswith("_") or not inspect.iscoroutinefunction(
            getattr(self._implementation, name)
        ):
            raise AttributeError(name)

        async def execute(*args, **kwargs):
            async with self._transactions() as session:
                instance = self._implementation(**{self._field: session}, **self._dependencies)
                return await getattr(instance, name)(*args, **kwargs)

        return execute


def repository(key: type, implementation: type) -> Service:
    """Bind an async repository. Only the session is replaced for per-operation calls."""
    constructor = implementation.__init__
    hints = get_type_hints(constructor)
    params = list(inspect.signature(constructor).parameters.values())[1:]
    fields = [p.name for p in params if hints.get(p.name) is AsyncSession]
    if len(fields) != 1 or any(
        p.name not in hints or p.kind not in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
        for p in params
    ):
        raise TypeError("Declare typed repository dependencies and exactly one AsyncSession")
    field = fields[0]

    def bind(**dependencies):
        unit = dependencies.pop(field)
        if unit._session is None:
            return _Operations(unit.transactions, implementation, field, dependencies)
        return implementation(**{field: unit.session}, **dependencies)

    # Preserve the implementation's other inputs in the validated dependency graph.
    bind.__name__ = implementation.__name__
    bind.__signature__ = inspect.Signature(params)
    bind.__annotations__ = {**hints, field: SQLAlchemyUnitOfWork, "return": key}
    return Service(key, bind, scope="call")


class Database(Plugin):
    """Provide an application pool. Build and inspection never connect to the database."""

    engine = needs(AsyncEngine)

    def __init__(
        self,
        url: str | URL | Callable[[], str | URL],
        *,
        migrations: Path | None = None,
        per_operation: Callable[[Handler], bool] | None = None,
        **engine_options,
    ):
        self.url = url
        self.options = engine_options
        self.migrations = migrations
        self.per_operation = per_operation

        def pool() -> _Pool:
            return _Pool(self.create_engine())

        def transactions(engine: AsyncEngine) -> Transactions:
            return Transactions(engine, per_operation)

        self.services = (
            Service(_Pool, pool),
            Service(AsyncEngine, _engine),
            Service(Transactions, transactions),
            Service(SQLAlchemyUnitOfWork, scope="call"),
            Service(AsyncSession, _session, scope="call"),
        )

    def create_engine(self):
        url = self.url() if callable(self.url) else self.url
        return create_async_engine(url, **self.options)

    def validate_plan(self, plan):
        if self.per_operation:
            for handler in plan.handlers:
                if self.per_operation(handler) and any(
                    n.declaration.key is AsyncSession for n in plan.dependencies(handler)
                ):
                    raise handler.error(
                        "sql.session",
                        "Long-running handler retains AsyncSession",
                        "Use repository() or inject Transactions",
                    )

    async def setup(self, scope: Scope):
        if self.migrations is not None:
            from .migrations import require_current

            async with self.engine.connect() as connection:
                await connection.run_sync(require_current, self.migrations)
