"""HS classification runs (read) and decisions (append and read), tenant-scoped (ADR 0084
amendment 2). Neither repository can update or delete: both tables are history."""

from __future__ import annotations

import builtins
import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.hs_classification import HsClassificationDecision, HsClassificationRun


class HsRunReader:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get(self, run_id: uuid.UUID) -> HsClassificationRun | None:
        return await self._db.get(HsClassificationRun, run_id)

    async def latest(self, product_id: uuid.UUID, country: str) -> HsClassificationRun | None:
        stmt = (
            select(HsClassificationRun)
            .where(
                HsClassificationRun.product_id == product_id,
                HsClassificationRun.country == country,
            )
            .order_by(HsClassificationRun.created_at.desc(), HsClassificationRun.id.desc())
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()


def _newest_first(product_id: uuid.UUID, country: str) -> Select[HsClassificationDecision]:
    return (
        select(HsClassificationDecision)
        .where(
            HsClassificationDecision.product_id == product_id,
            HsClassificationDecision.country == country,
        )
        .order_by(HsClassificationDecision.created_at.desc(), HsClassificationDecision.id.desc())
    )


class HsDecisionRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def append(self, decision: HsClassificationDecision) -> None:
        self._db.add(decision)
        await self._db.flush()

    async def recent(
        self, product_id: uuid.UUID, country: str, *, limit: int
    ) -> builtins.list[HsClassificationDecision]:
        stmt = _newest_first(product_id, country).limit(limit)
        return builtins.list((await self._db.execute(stmt)).scalars())

    async def latest_with_code(
        self, product_id: uuid.UUID, country: str
    ) -> HsClassificationDecision | None:
        """The latest approval or correction."""
        stmt = (
            _newest_first(product_id, country)
            .where(HsClassificationDecision.code.is_not(None))
            .limit(1)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()
