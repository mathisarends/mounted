from uuid import UUID

from .domain import Task, TaskRepository


class TaskMissing(Exception):
    pass


class TaskService:
    def __init__(self, repository: TaskRepository) -> None:
        self._repository = repository

    async def get(self, task_id: UUID, *, owner_id: UUID) -> Task:
        task = await self._repository.find(task_id, owner_id=owner_id)
        if task is None:
            raise TaskMissing
        return task

    async def complete(self, task_id: UUID, *, owner_id: UUID) -> Task:
        task = await self.get(task_id, owner_id=owner_id)
        completed = task.complete()
        if completed != task:
            await self._repository.save(completed)
        return completed
