"""Ask for HS code options for a product (PRD-03b; ADR 0084 amendment 2) — thin."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.deps import require, require_ai
from app.api.deps.hs_suggestion import get_hs_suggestion_service
from app.api.deps.hs_switch import require_hs_classification
from app.api.screens import screens
from app.core.ai_features import AIFeature
from app.core.permissions import Permission
from app.schemas.hs_classification import HsRunCreate, HsRunRead
from app.services.hs_suggestion_service import HsSuggestionService

router = APIRouter(prefix="/products", tags=["products"])


@router.post(
    "/{product_id}/hs-classification/runs",
    response_model=HsRunRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[
        Depends(require_hs_classification),
        Depends(require(Permission.TRADE_WRITE)),
        Depends(require_ai(AIFeature.FORM_DRAFTS)),
    ],
    summary="Suggest up to three tariff lines for the product, or ask one question",
    openapi_extra=screens("PRD-03b"),
)
async def create_hs_run(
    product_id: uuid.UUID,
    body: HsRunCreate,
    service: Annotated[HsSuggestionService, Depends(get_hs_suggestion_service)],
) -> HsRunRead:
    """Only tariff lines in force on the date are offered. Nothing on the product changes: a
    person decides with `POST …/decisions`. Answer a question by asking again with `answers`."""
    return await service.run(product_id, body)
