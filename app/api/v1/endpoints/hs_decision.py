"""Decide a product's HS code and read its history (PRD-03b; ADR 0084 amendment 2) — thin."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, status

from app.api.deps import require
from app.api.deps.hs_decision import get_hs_decision_service
from app.api.deps.hs_switch import require_hs_classification
from app.api.screens import screens
from app.core.http import parse_if_match
from app.core.permissions import Permission
from app.schemas.hs_classification import (
    HsClassificationOverview,
    HsDecisionCreate,
    HsDecisionResult,
)
from app.services.hs_decision_service import HsDecisionService

router = APIRouter(prefix="/products", tags=["products"])
ON = Depends(require_hs_classification)
Service = Annotated[HsDecisionService, Depends(get_hs_decision_service)]


@router.get(
    "/{product_id}/hs-classification",
    response_model=HsClassificationOverview,
    dependencies=[ON, Depends(require(Permission.TRADE_READ))],
    summary="The saved code, the latest suggestion and every decision in one country",
    openapi_extra=screens("PRD-03b"),
)
async def get_hs_classification(
    product_id: uuid.UUID,
    service: Service,
    country: Annotated[str, Query(pattern=r"^[A-Z]{2}$")],
    on: Annotated[date | None, Query(description="Today when left out.")] = None,
) -> HsClassificationOverview:
    return await service.overview(product_id, country, on=on)


@router.post(
    "/{product_id}/hs-classification/decisions",
    response_model=HsDecisionResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ON, Depends(require(Permission.TRADE_WRITE))],
    summary="Approve, correct or reject the suggested code",
    openapi_extra=screens("PRD-03b"),
)
async def create_hs_decision(
    product_id: uuid.UUID,
    body: HsDecisionCreate,
    service: Service,
    if_match: Annotated[str | None, Header()] = None,
) -> HsDecisionResult:
    """Approving or correcting saves the export code; it needs `If-Match` with the saved
    classification's version when there is one. The line must be in force on the date."""
    expected = parse_if_match(if_match) if if_match is not None else None
    return await service.decide(product_id, body, expected_version=expected)
