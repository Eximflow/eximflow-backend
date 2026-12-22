"""Data access of HS suggestions (ADR 0084 amendment 2): the lines in force that could fit, and
the stored runs."""

from __future__ import annotations

import builtins
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import date

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.hs_classification import HsClassificationRun
from app.models.reference import HsHeading, TariffLine
from app.repositories.activity import EventRepository
from app.repositories.base import BaseRepository
from app.repositories.product import ProductRepository
from app.rules.hs_candidates import TariffCandidate


class HsClassificationRunRepository(BaseRepository[HsClassificationRun]):
    model = HsClassificationRun


class HsCandidateRepository:
    """Lines of one country in force on one day, with their heading's description."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def any_in_force(self, country: str, on: date) -> bool:
        stmt = select(TariffLine.code).where(_in_force(country, on)).limit(1)
        return (await self.db.execute(stmt)).first() is not None

    async def matching(
        self, country: str, on: date, pattern: str
    ) -> builtins.list[TariffCandidate]:
        """Whose description or heading matches the regular expression, ignoring case."""
        return await self._lines(
            country,
            on,
            or_(
                TariffLine.description.regexp_match(pattern, flags="i"),
                HsHeading.description.regexp_match(pattern, flags="i"),
            ),
        )

    async def in_subheadings(
        self, country: str, on: date, hs6: Sequence[str]
    ) -> builtins.list[TariffCandidate]:
        return await self._lines(country, on, TariffLine.hs6.in_(hs6))

    async def _lines(
        self, country: str, on: date, where: ColumnElement[bool]
    ) -> builtins.list[TariffCandidate]:
        stmt = (
            select(TariffLine, func.coalesce(HsHeading.description, ""))
            .outerjoin(HsHeading, HsHeading.code == func.left(TariffLine.code, 4))
            .where(_in_force(country, on), where)
            .order_by(TariffLine.code, TariffLine.valid_from)
        )
        return [
            TariffCandidate(
                country=line.country,
                code=line.code,
                hs6=line.hs6,
                description=line.description,
                heading=heading,
                schedule=line.schedule,
                unit=line.unit,
                edition=line.edition,
                valid_from=line.valid_from,
                valid_to=line.valid_to,
            )
            for line, heading in (await self.db.execute(stmt)).tuples()
        ]


def _in_force(country: str, on: date) -> ColumnElement[bool]:
    return and_(
        TariffLine.country == country,
        TariffLine.valid_from <= on,
        or_(TariffLine.valid_to.is_(None), TariffLine.valid_to >= on),
    )


@dataclass(frozen=True)
class HsSuggestionRepositories:
    products: ProductRepository
    lines: HsCandidateRepository
    runs: HsClassificationRunRepository
    events: EventRepository


type HsSuggestionScope = Callable[
    [TenantContext], AbstractAsyncContextManager[HsSuggestionRepositories]
]


def hs_suggestion_scope(sessions: SessionMaker) -> HsSuggestionScope:
    """Short tenant transactions, one per `async with`: none is held across the model call."""

    @asynccontextmanager
    async def scope(ctx: TenantContext) -> AsyncIterator[HsSuggestionRepositories]:
        async with tenant_session(ctx, sessions) as session:
            yield HsSuggestionRepositories(
                products=ProductRepository(session),
                lines=HsCandidateRepository(session),
                runs=HsClassificationRunRepository(session),
                events=EventRepository(session),
            )

    return scope
