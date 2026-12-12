from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol, Self
from uuid import UUID


class Status(StrEnum):
    OPEN = "open"
    BLOCKED = "blocked"
    DONE = "done"


class TaskBlocked(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Task:
    id: UUID
    owner_id: UUID
    status: Status

    def complete(self) -> Self:
        if self.status is Status.BLOCKED:
            raise TaskBlocked
        if self.status is Status.DONE:
            return self
        return replace(self, status=Status.DONE)


class TaskRepository(Protocol):
    async def find(self, task_id: UUID, *, owner_id: UUID) -> Task | None:
        """Return the owner's task or None if absent or invisible."""

    async def save(self, task: Task) -> None:
        """Persist the task within the current unit of work."""
