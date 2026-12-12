from dataclasses import dataclass
from uuid import UUID

from mounted import Inject, Plugin, http, needs

from ..identity import Actor
from .application import TaskMissing, TaskService
from .domain import Status, TaskBlocked


@dataclass(frozen=True, slots=True)
class TaskView:
    id: UUID
    status: Status


missing = http.error(TaskMissing, status=404, code="task_missing")
blocked = http.error(TaskBlocked, status=409, code="task_blocked")


class TasksHTTP(Plugin, scope="call"):
    service = needs(TaskService)

    @http.get("/tasks/{task_id}", name="tasks.get", raises=[missing])
    async def get(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.get(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)

    @http.post("/tasks/{task_id}/completion", name="tasks.complete", raises=[missing, blocked])
    async def complete(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.complete(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)
