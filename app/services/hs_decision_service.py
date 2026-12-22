from __future__ import annotations

import uuid
from datetime import date

from app.schemas.hs_classification import (
    HsClassificationOverview,
    HsDecisionCreate,
    HsDecisionResult,
)


class HsDecisionService:
    async def overview(
        self, product_id: uuid.UUID, country: str, *, on: date | None
    ) -> HsClassificationOverview:
        raise NotImplementedError

    async def decide(
        self, product_id: uuid.UUID, data: HsDecisionCreate, *, expected_version: int | None
    ) -> HsDecisionResult:
        raise NotImplementedError
