from uuid import UUID

from sqlalchemy import Column, MetaData, String, Table, Uuid, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mounted import Inject, Plugin, http
from mounted.auth import Principal
from mounted.jobs import job

activity = Table(
    "mounted_activity",
    MetaData(),
    Column("id", Uuid, primary_key=True),
    Column("owner", String, nullable=False),
    Column("action", String, nullable=False),
)


class Activity(Plugin):
    @job("notes.activity")
    async def record(
        self, session: Inject[AsyncSession], event_id: UUID, owner: str, action: str
    ) -> None:
        # A redelivery after a crash cannot count the same fact twice.
        statement = insert(activity).values(id=event_id, owner=owner, action=action)
        await session.execute(statement.on_conflict_do_nothing(index_elements=[activity.c.id]))

    @http.get("/activity", permissions=["notes:read"])
    async def counts(
        self, user: Inject[Principal], session: Inject[AsyncSession]
    ) -> dict[str, int]:
        rows = await session.execute(
            select(activity.c.action, func.count())
            .where(activity.c.owner == user.subject)
            .group_by(activity.c.action)
        )
        return {action: count for action, count in rows}
