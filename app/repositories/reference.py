"""Repositories for the global reference tables (read side) and the seed upsert (owner side).

Reference tables carry no `tenant_id`; the app role can only SELECT them, so the write path here
works only on an owner-role session (the seed command and tests).
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import batched
from typing import ClassVar, cast

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Integer,
    Select,
    SQLColumnExpression,
    String,
    Table,
    and_,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
    union_all,
)
from sqlalchemy import (
    cast as sa_cast,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core import copy
from app.core.exceptions import BadRequestError
from app.core.pagination import CursorValue, clamp_limit, decode_cursor, encode_cursor
from app.core.reference_constants import HsLevel, PortFunction, UnitKind
from app.db.base import Base
from app.models.reference import (
    ContainerType,
    Country,
    Currency,
    HsChapter,
    HsHeading,
    HsSection,
    ImdgClass,
    Incoterm,
    PackageType,
    Port,
    TariffLine,
    Unit,
)
from app.repositories.base import BaseRepository

# ----------------------------------------------------------------------------------- read side


class CodeRepository[ModelT: Base](BaseRepository[ModelT]):
    """A reference table keyed by a natural code, small enough to return whole."""

    order_by: ClassVar[tuple[InstrumentedAttribute[CursorValue], ...]]

    async def get_by_code(self, code: str) -> ModelT | None:
        return await self.db.get(self.model, code)

    async def list_all(self) -> builtins.list[ModelT]:
        return await self._all(select(self.model))

    async def _all(self, stmt: Select[ModelT]) -> builtins.list[ModelT]:
        return list((await self.db.execute(stmt.order_by(*self.order_by))).scalars())


class CountryRepository(CodeRepository[Country]):
    model = Country
    order_by = (Country.name, Country.iso2)


class CurrencyRepository(CodeRepository[Currency]):
    model = Currency
    order_by = (Currency.code,)


class IncotermRepository(CodeRepository[Incoterm]):
    model = Incoterm
    order_by = (Incoterm.sort_order, Incoterm.code)


class UnitRepository(CodeRepository[Unit]):
    model = Unit
    order_by = (Unit.kind, Unit.code)

    async def list_by_kind(self, kind: UnitKind | None) -> builtins.list[Unit]:
        stmt = select(Unit)
        if kind is not None:
            stmt = stmt.where(Unit.kind == kind.value)
        return await self._all(stmt)


class PackageTypeRepository(CodeRepository[PackageType]):
    model = PackageType
    order_by = (PackageType.code,)


class ContainerTypeRepository(CodeRepository[ContainerType]):
    model = ContainerType
    order_by = (ContainerType.length_ft, ContainerType.code)


class ImdgClassRepository(CodeRepository[ImdgClass]):
    model = ImdgClass
    order_by = (ImdgClass.code,)


_PORT_FUNCTION_COLUMN: Mapping[PortFunction, InstrumentedAttribute[bool]] = {
    PortFunction.SEAPORT: Port.is_seaport,
    PortFunction.RAIL: Port.is_rail,
    PortFunction.ROAD: Port.is_road,
    PortFunction.AIRPORT: Port.is_airport,
    PortFunction.ICD: Port.is_icd,
}


class PortRepository(CodeRepository[Port]):
    model = Port
    order_by = (Port.name, Port.unlocode)

    async def search(
        self,
        *,
        q: str | None,
        country: str | None,
        function: PortFunction | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[Port], str | None]:
        """`q` is already ASCII-folded: it matches the folded name anywhere, or a code prefix."""
        stmt = select(Port)
        if q:
            stmt = stmt.where(
                or_(
                    Port.name_ascii.icontains(q, autoescape=True),
                    Port.unlocode.startswith(q.upper(), autoescape=True),
                )
            )
        if country:
            stmt = stmt.where(Port.country_code == country)
        if function is not None:
            stmt = stmt.where(_PORT_FUNCTION_COLUMN[function].is_(True))
        return await self.page(
            stmt,
            sort=cast(Sequence[InstrumentedAttribute[CursorValue]], self.order_by),
            cursor=cursor,
            limit=limit,
        )


@dataclass(frozen=True)
class HsEntry:
    level: HsLevel
    code: str
    parent_code: str | None
    description: str


_HS_LEVEL_RANK = {HsLevel.SECTION: 1, HsLevel.CHAPTER: 2, HsLevel.HEADING: 3}


class HsRepository:
    """Search across sections, chapters and headings as one ordered list: (level, code)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def _level_select(level: HsLevel, q: str | None) -> Select[int, str, str, str | None, str]:
        code: SQLColumnExpression[str]
        parent: SQLColumnExpression[str | None]
        desc: SQLColumnExpression[str]
        # Unique within a level and in reading order: Roman section codes sort by their number.
        sort_key: SQLColumnExpression[str]
        if level is HsLevel.SECTION:
            code, parent, desc = HsSection.code, literal(None, String), HsSection.description
            sort_key = func.lpad(sa_cast(HsSection.number, String), 2, "0")
        elif level is HsLevel.CHAPTER:
            code, parent, desc = HsChapter.code, HsChapter.section_code, HsChapter.description
            sort_key = sa_cast(HsChapter.code, String)
        else:
            code, parent, desc = HsHeading.code, HsHeading.chapter_code, HsHeading.description
            sort_key = sa_cast(HsHeading.code, String)
        stmt = select(
            literal(_HS_LEVEL_RANK[level], Integer).label("rank"),
            sort_key.label("sort_key"),
            code.label("code"),
            parent.label("parent_code"),
            desc.label("description"),
        )
        if q:
            stmt = stmt.where(
                or_(code.startswith(q.upper(), autoescape=True), desc.icontains(q, autoescape=True))
            )
        return stmt

    async def search(
        self,
        *,
        q: str | None,
        level: HsLevel | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[HsEntry], str | None]:
        levels = [level] if level is not None else list(HsLevel)
        union = union_all(*(self._level_select(lv, q) for lv in levels)).subquery("hs")
        key = tuple_(union.c.rank, union.c.sort_key)
        stmt = select(
            union.c.rank, union.c.sort_key, union.c.code, union.c.parent_code, union.c.description
        )
        if cursor is not None:
            rank, sort_key = decode_cursor(cursor, arity=2)
            if not isinstance(rank, int) or isinstance(rank, bool) or not isinstance(sort_key, str):
                raise BadRequestError(copy.REFERENCE["bad_cursor"])
            stmt = stmt.where(key > tuple_(literal(rank, Integer), literal(sort_key, String)))
        size = clamp_limit(limit)
        stmt = stmt.order_by(union.c.rank, union.c.sort_key).limit(size + 1)
        rows = (await self.db.execute(stmt)).all()
        by_rank = {v: k for k, v in _HS_LEVEL_RANK.items()}
        page = rows[:size]
        entries = [
            HsEntry(
                level=by_rank[r.rank],
                code=r.code,
                parent_code=r.parent_code,
                description=r.description,
            )
            for r in page
        ]
        if len(rows) <= size:
            return entries, None
        return entries, encode_cursor((page[-1].rank, page[-1].sort_key))


class TariffRepository(BaseRepository[TariffLine]):
    """National tariff lines of one country (ADR 0084): a code prefix (digits only) or words of
    the description; ordered by code."""

    model = TariffLine

    async def search(
        self, *, country: str, q: str | None, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[TariffLine], str | None]:
        stmt = select(TariffLine).where(TariffLine.country == country)
        if q:
            digits = "".join(ch for ch in q if ch.isdigit())
            words = q if not digits or any(ch.isalpha() for ch in q) else None
            clauses = []
            if digits and words is None:
                clauses.append(TariffLine.code.startswith(digits, autoescape=True))
            if words:
                clauses.append(TariffLine.description.icontains(words, autoescape=True))
            stmt = stmt.where(or_(*clauses))
        return await self.page(
            stmt, sort=[TariffLine.code, TariffLine.valid_from], cursor=cursor, limit=limit
        )

    async def under_prefix(
        self, *, country: str, prefix: str, on: date, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[TariffLine], str | None]:
        """The lines in force on `on` whose code starts with `prefix` (digits only)."""
        stmt = select(TariffLine).where(
            TariffLine.country == country,
            TariffLine.code.startswith(prefix, autoescape=True),
            _in_force(on),
        )
        return await self.page(
            stmt, sort=[TariffLine.code, TariffLine.valid_from], cursor=cursor, limit=limit
        )

    async def in_force(self, country: str, codes: Sequence[str], on: date) -> set[str]:
        """Which of `codes` are lines of `country` in force on `on`."""
        stmt = select(TariffLine.code).where(
            TariffLine.country == country, TariffLine.code.in_(codes), _in_force(on)
        )
        return set((await self.db.execute(stmt)).scalars())

    async def held_subheadings(self, country: str, hs6: Sequence[str]) -> set[str]:
        """Which HS-6 subheadings have at least one line loaded, on any date."""
        stmt = (
            select(TariffLine.hs6)
            .where(TariffLine.country == country, TariffLine.hs6.in_(hs6))
            .distinct()
        )
        return set((await self.db.execute(stmt)).scalars())


def _in_force(on: date) -> ColumnElement[bool]:
    return and_(
        TariffLine.valid_from <= on, or_(TariffLine.valid_to.is_(None), TariffLine.valid_to >= on)
    )


# ---------------------------------------------------------------------------------- seed side


@dataclass(frozen=True)
class UpsertResult:
    inserted: int
    updated: int
    unchanged: int


class ReferenceSeedRepository:
    """Idempotent bulk upsert by primary key. Needs an owner-role session."""

    # asyncpg allows 32767 bind parameters per statement; the widest table has 16 columns.
    batch_size: ClassVar[int] = 1000

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def upsert(
        self, model: type[Base], records: Sequence[Mapping[str, object]]
    ) -> UpsertResult:
        table = cast(Table, model.__table__)
        pk = [c.name for c in table.primary_key.columns]
        data_cols = [c.name for c in table.columns if not c.primary_key]
        stmt = pg_insert(table)
        excluded = stmt.excluded
        upsert = stmt.on_conflict_do_update(
            index_elements=pk,
            set_={c: excluded[c] for c in data_cols},
            # Skip rows that would not change, so a re-run reports them as unchanged.
            where=tuple_(*(table.c[c] for c in data_cols)).is_distinct_from(
                tuple_(*(excluded[c] for c in data_cols))
            ),
        ).returning(literal_column("(xmax = 0)", Boolean))
        inserted = updated = 0
        for batch in batched(records, self.batch_size):
            # executemany + RETURNING: SQLAlchemy's "insertmanyvalues" compiles the statement once
            # and sends multi-row VALUES pages, far faster than compiling a literal VALUES list.
            flags = list((await self.db.execute(upsert, [dict(r) for r in batch])).scalars())
            inserted += sum(1 for f in flags if f)
            updated += sum(1 for f in flags if not f)
        return UpsertResult(inserted, updated, len(records) - inserted - updated)
