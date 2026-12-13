"""An authenticated CRUD resource using the SQLAlchemy plugin."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy import Column, MetaData, String, Table, Text, Uuid, delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mounted import App, Plugin, Service, http, needs
from mounted.agents import Tools, tool
from mounted.auth import JWT, Principal, role
from mounted.events import Events, Realtime, Subscription
from mounted.jobs import Jobs, Outbox
from mounted.queries import Limit, Offset, Page, paginate
from mounted.sqlalchemy import Database
from mounted.sse import SSE

from .activity import Activity
from .changes import Changed, LiveNotes, changes

metadata = MetaData()
notes = Table(
    "mounted_notes",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("owner", String, nullable=False, index=True),
    Column("title", String(200), nullable=False),
    Column("text", Text, nullable=False),
)
PUBLIC = (notes.c.id, notes.c.title, notes.c.text)


class NewNote(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    text: str


class EditText(BaseModel):
    text: str


class Note(NewNote):
    id: UUID


class Missing(Exception):
    pass


missing = http.error(Missing, status=404, code="note_missing")


class NoteReader:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find(self, note_id: UUID, *, owner: str) -> Note | None:
        statement = select(*PUBLIC).where(notes.c.id == note_id, notes.c.owner == owner)
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return None if row is None else Note.model_validate(row)


class NoteTools(Plugin, scope="call"):
    reader = needs(NoteReader)
    actor = needs(Principal)

    @tool(
        "get_note",
        description="Read one of the caller's notes by ID",
        channels=["mcp", "harnessed"],
        permissions=["tools:notes:read"],
        readonly=True,
    )
    async def get_note(self, note_id: UUID) -> Note | None:
        return await self.reader.find(note_id, owner=self.actor.subject)


class Notes(Plugin, scope="call"):
    reader = needs(NoteReader)
    user = needs(Principal)
    session = needs(AsyncSession)
    events = needs(Events)
    queue = needs(Outbox)

    def owned(self, note_id: UUID):
        return (notes.c.owner == self.user.subject) & (notes.c.id == note_id)

    async def one(self, statement, action=None) -> Note:
        row = (await self.session.execute(statement)).mappings().one_or_none()
        if row is None:
            raise Missing
        note = Note.model_validate(row)
        if action:
            self.events.record(Changed(note.id, self.user.subject, action))
            await self.queue.enqueue(
                "notes.activity", event_id=uuid4(), owner=self.user.subject, action=action
            )
        return note

    @http.get("/notes", permissions=["notes:read"])
    async def list_notes(self) -> list[Note]:
        query = select(*PUBLIC).where(notes.c.owner == self.user.subject).order_by(notes.c.id)
        return [Note.model_validate(row) for row in (await self.session.execute(query)).mappings()]

    @http.get("/notes/page", permissions=["notes:read"], tags=["Notes"])
    async def page(
        self,
        limit: Limit = 25,
        offset: Offset = 0,
        sort: Literal["title", "-title", "id", "-id"] = "title",
        title: Annotated[str, Field(max_length=200)] = "",
    ) -> Page[Note]:
        """Filter titles by literal case-insensitive substring, then order and page."""
        query = select(*PUBLIC).where(notes.c.owner == self.user.subject)
        return await paginate(
            self.session,
            query,
            Note,
            limit=limit,
            offset=offset,
            sort=sort,
            columns={"title": notes.c.title, "id": notes.c.id},
            unique=notes.c.id,
            filters=(notes.c.title.icontains(title, autoescape=True),) if title else (),
        )

    @http.get("/notes/{note_id}", permissions=["notes:read"], raises=[missing])
    async def get(self, note_id: UUID) -> Note:
        note = await self.reader.find(note_id, owner=self.user.subject)
        if note is None:
            raise Missing
        return note

    @http.post("/notes", status=201, permissions=["notes:write"])
    async def create(self, data: NewNote) -> http.Reply[Note]:
        note = await self.one(
            insert(notes)
            .values(id=uuid4(), owner=self.user.subject, **data.model_dump())
            .returning(*PUBLIC),
            "created",
        )
        return http.Reply(note, {"Location": f"/notes/{note.id}"})

    @http.put("/notes/{note_id}", permissions=["notes:write"], raises=[missing])
    async def replace(self, note_id: UUID, data: NewNote) -> Note:
        return await self.one(
            update(notes).where(self.owned(note_id)).values(**data.model_dump()).returning(*PUBLIC),
            "updated",
        )

    @http.patch("/notes/{note_id}", permissions=["notes:write"], raises=[missing])
    async def edit(self, note_id: UUID, data: EditText) -> Note:
        return await self.one(
            update(notes).where(self.owned(note_id)).values(text=data.text).returning(*PUBLIC),
            "updated",
        )

    @http.delete(
        "/notes/{note_id}",
        status=204,
        permissions=["notes:delete"],
        policies=[role("editor")],
        raises=[missing],
    )
    async def remove(self, note_id: UUID) -> None:
        await self.one(delete(notes).where(self.owned(note_id)).returning(*PUBLIC), "deleted")


def create_app(database: Database, auth: JWT, *, docs=True, plugins=()) -> App:
    return App(
        title="Notes",
        docs=docs,
        plugins=[
            database,
            auth,
            Service(NoteReader, scope="call"),
            Tools(),
            NoteTools(),
            Notes(),
            Jobs(poll_interval=0.25),
            Activity(),
            Realtime(),
            SSE(),
            LiveNotes(),
            Subscription("/ws/notes", changes, permission="notes:read", verify=auth.verify),
            *plugins,
        ],
    )
