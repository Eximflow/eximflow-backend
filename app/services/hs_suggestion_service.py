from __future__ import annotations

import uuid

from app.schemas.hs_classification import HsRunCreate, HsRunRead


class HsSuggestionService:
    async def run(self, product_id: uuid.UUID, data: HsRunCreate) -> HsRunRead:
        raise NotImplementedError
