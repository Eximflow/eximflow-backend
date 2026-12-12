"""Landed cost of an import shipment, apportioned per line (#103, BM-119, SHP-23) — thin, read
only. Needs `finance:read`; a role whose field policy hides costs gets 403 `costs_hidden`."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import require
from app.api.deps.landed_cost import get_landed_cost_service
from app.api.screens import screens
from app.core.permissions import Permission
from app.core.problem_codes import problems
from app.core.problem_codes.landed_cost import (
    LANDED_COST_BASIS_MISSING,
    LANDED_COST_MIXED_UNITS,
    LANDED_COST_NOT_IMPORT,
)
from app.core.problem_codes.records import COSTS_HIDDEN
from app.schemas.import_side import LandedCostBasis, LandedCostRead
from app.services.import_side.landed_cost_service import LandedCostService

router = APIRouter(tags=["shipments"])


@router.get(
    "/shipments/{shipment_id}/landed-cost",
    response_model=LandedCostRead,
    dependencies=[Depends(require(Permission.FINANCE_READ))],
    operation_id="get_shipment_landed_cost",
    summary="Landed cost of an import shipment, per line",
    openapi_extra={
        **screens("SHP-23"),
        **problems(
            COSTS_HIDDEN,
            LANDED_COST_NOT_IMPORT,
            LANDED_COST_BASIS_MISSING,
            LANDED_COST_MIXED_UNITS,
        ),
    },
)
async def get_shipment_landed_cost(
    shipment_id: uuid.UUID,
    service: Annotated[LandedCostService, Depends(get_landed_cost_service)],
    basis: Annotated[
        LandedCostBasis,
        Query(description="Spread shipment costs by line value, gross weight or quantity"),
    ] = "value",
) -> LandedCostRead:
    """Goods value + duty + non-recoverable tax + freight + insurance + broker and port charges
    (+ bank and other), in the workspace's base currency, spread over the lines by `basis` so
    each line ties exactly to the totals. Recoverable import tax is shown apart. Costs with no
    record are listed in `missing`; amounts without a recorded exchange rate in `unconverted`
    (left out of the totals), and possible double counting in `warnings`. 409
    `landed_cost_not_import`; 422 `landed_cost_basis_missing`, `landed_cost_mixed_units`; 403
    `costs_hidden`."""
    return await service.get(shipment_id, basis)
