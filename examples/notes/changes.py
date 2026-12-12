from dataclasses import dataclass
from uuid import UUID

from mounted import Inject, Plugin, http
from mounted.auth import Principal
from mounted.events import EventBus, Feed


@dataclass(frozen=True)
class Changed:
    id: UUID
    owner: str
    action: str


changes = Feed(
    Changed, lambda event: event.owner, lambda event: {"id": str(event.id), "action": event.action}
)


class LiveNotes(Plugin):
    @http.get("/events/notes", permissions=["notes:read"])
    def updates(self, user: Inject[Principal], bus: Inject[EventBus]) -> http.EventStream:
        return bus.stream(changes, user.subject)
