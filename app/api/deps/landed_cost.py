"""#103 landed cost of an import shipment (BM-119)."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import DB, get_current_user, get_tenant_context
from app.core.tenancy import TenantContext
from app.repositories.landed_cost import LandedCostRepository
from app.schemas.auth import CurrentUser
from app.services.import_side.landed_cost_service import LandedCostService


def get_landed_cost_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> LandedCostService:
    """Landed cost per line; refused when the caller's field policy hides freight, vendor bill or customs job
    costs (ADR 0025, 0145)."""
    return LandedCostService(ctx.tenant_id, LandedCostRepository(db), current.policy)
