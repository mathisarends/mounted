from collections.abc import Iterable
from uuid import UUID

from mounted import Call

from .domain import Task


class MemoryStore:
    def __init__(self, seed: Iterable[Task]):
        self.tasks = {task.id: task for task in seed}
        self.writes = 0


class MemoryTasks:
    """Stage writes privately until the adapter has rendered the response."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self.pending: dict[UUID, Task] = {}

    def setup(self, scope: Call):
        scope.participate(self)

    async def find(self, task_id: UUID, *, owner_id: UUID) -> Task | None:
        task = self.pending.get(task_id) or self.store.tasks.get(task_id)
        return task if task and task.owner_id == owner_id else None

    async def save(self, task: Task) -> None:
        self.pending[task.id] = task

    async def commit(self):
        self.store.tasks.update(self.pending)
        self.store.writes += len(self.pending)
        self.pending.clear()

    async def rollback(self):
        self.pending.clear()
