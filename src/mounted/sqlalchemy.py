"""Optional async SQLAlchemy bindings. Install mounted[postgres] for PostgreSQL."""

from collections.abc import Callable

from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from . import Call, Plugin, Scope, Service


class _Pool:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    def setup(self, scope: Scope):
        scope.effect(self.engine.dispose)


def _engine(pool: _Pool) -> AsyncEngine:
    return pool.engine


class SQLAlchemyUnitOfWork:
    """One session and transaction shared by all repositories in this call."""

    def __init__(self, engine: AsyncEngine):
        self.session = AsyncSession(engine, expire_on_commit=False)

    async def setup(self, scope: Call):
        scope.effect(self.session.close)
        scope.participate(self)
        await self.session.begin()

    async def commit(self):
        await self.session.commit()

    async def rollback(self):
        await self.session.rollback()


def _session(unit: SQLAlchemyUnitOfWork) -> AsyncSession:
    return unit.session


class Database(Plugin):
    """Provide an app-owned async engine and a transactional session per call.

    A URL factory runs at startup. No connections or schema changes during build.
    Pass engine options through to SQLAlchemy's create_async_engine.
    """

    def __init__(self, url: str | URL | Callable[[], str | URL], **engine_options):
        def pool() -> _Pool:
            resolved = url() if callable(url) else url
            return _Pool(create_async_engine(resolved, **engine_options))

        self.services = (
            Service(_Pool, pool),
            Service(AsyncEngine, _engine),
            Service(SQLAlchemyUnitOfWork, scope="call"),
            Service(AsyncSession, _session, scope="call"),
        )
