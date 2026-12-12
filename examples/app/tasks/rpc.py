from uuid import UUID

from mounted import Inject, Plugin, needs
from mounted.rpc import rpc

from ..identity import Actor
from .application import TaskMissing, TaskService
from .domain import TaskBlocked
from .presentation import TaskView

missing = rpc.error(TaskMissing, code="task_missing")
blocked = rpc.error(TaskBlocked, code="task_blocked")


class TasksRPC(Plugin, scope="call"):
    service = needs(TaskService)

    @rpc.method("tasks.get", raises=[missing])
    async def get(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.get(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)

    @rpc.method("tasks.complete", raises=[missing, blocked])
    async def complete(self, task_id: UUID, actor: Inject[Actor]) -> TaskView:
        task = await self.service.complete(task_id, owner_id=actor.user_id)
        return TaskView(task.id, task.status)
