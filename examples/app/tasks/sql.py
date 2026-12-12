"""An owner-filtered SQL repository for the same TaskService."""

from uuid import UUID

from sqlalchemy import Column, Enum, Integer, MetaData, Table, Uuid, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .domain import Status, Task

metadata = MetaData()
tasks = Table(
    "mounted_tasks",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("owner_id", Uuid, nullable=False, index=True),
    Column("status", Enum(Status, native_enum=False), nullable=False),
    Column("revision", Integer, nullable=False, server_default="0"),
)


class SQLTasks:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find(self, task_id: UUID, *, owner_id: UUID) -> Task | None:
        # Keep the read and possible state transition together under the same row lock.
        statement = (
            select(tasks.c.id, tasks.c.owner_id, tasks.c.status)
            .where(tasks.c.id == task_id, tasks.c.owner_id == owner_id)
            .with_for_update()
        )
        row = (await self.session.execute(statement)).one_or_none()
        return Task(*row) if row is not None else None

    async def save(self, task: Task) -> None:
        await self.session.execute(
            update(tasks)
            .where(tasks.c.id == task.id, tasks.c.owner_id == task.owner_id)
            .values(status=task.status, revision=tasks.c.revision + 1)
        )
