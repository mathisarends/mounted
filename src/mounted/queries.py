"""Bounded pages over an application-supplied SQLAlchemy select."""

from collections.abc import Mapping
from typing import Annotated

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0, le=2_147_483_647)]


class Page[T](BaseModel):
    items: list[T]
    total: int
    next_offset: int | None


async def paginate[T: BaseModel](
    session: AsyncSession,
    query: Select,
    model: type[T],
    *,
    limit: int,
    offset: int,
    sort: str,
    columns: Mapping[str, ColumnElement],
    unique: ColumnElement,
    filters: tuple[ColumnElement, ...] = (),
) -> Page[T]:
    """Apply constraints before counting. Only server-declared columns are sortable."""
    if not 1 <= limit <= 100 or not 0 <= offset <= 2_147_483_647:
        raise ValueError("Invalid page bounds")
    column = columns.get(sort.removeprefix("-"))
    if column is None:
        raise ValueError("Unknown sort column")
    direction = column.desc() if sort.startswith("-") else column.asc()
    base = query.where(*filters).order_by(None)
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    statement = base.order_by(direction, unique.asc()).offset(offset).limit(limit)
    result = await session.execute(statement)
    items = [model.model_validate(row) for row in result.mappings()]
    end = offset + len(items)
    return Page[model](items=items, total=total, next_offset=end if items and end < total else None)
