from uuid import UUID

from mounted import App, Service

from .identity import ALICE, BOB, Authentication
from .tasks.domain import Status, Task, TaskRepository
from .tasks.infrastructure import MemoryStore, MemoryTasks
from .tasks.plugin import Tasks

SEED = (
    Task(UUID(int=1), ALICE.user_id, Status.OPEN),
    Task(UUID(int=2), ALICE.user_id, Status.BLOCKED),
    Task(UUID(int=3), BOB.user_id, Status.OPEN),
)
FEATURE = Tasks()


def make_store() -> MemoryStore:
    return MemoryStore(SEED)


def create_app(store_factory=make_store, *, extra_plugins=()) -> App:
    app = App(
        plugins=[
            Authentication(),
            Service(MemoryStore, store_factory),
            Service(TaskRepository, MemoryTasks, scope="call"),
            FEATURE,
            *extra_plugins,
        ]
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
