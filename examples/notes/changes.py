from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

from mounted import Inject, Plugin, sse
from mounted.auth import Principal
from mounted.events import EventBus, Feed


@dataclass(frozen=True)
class Changed:
    id: UUID
    owner: str
    action: str


@dataclass(frozen=True)
class NoteChange:
    """The public part of a change. It never carries the owner."""

    id: UUID
    action: str


changes = Feed(Changed, lambda event: event.owner, lambda event: NoteChange(event.id, event.action))


class LiveNotes(Plugin):
    @sse.stream("/events/notes", permissions=["notes:read"])
    def updates(self, user: Inject[Principal], bus: Inject[EventBus]) -> AsyncIterator[NoteChange]:
        return bus.listen(changes, user.subject)
