"""#867 tax refund claims: unutilised tax credit refunds (India: GST RFD-01)."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import DB, get_tenant_context
from app.core.tenancy import TenantContext
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.entity import LegalEntityRepository
from app.repositories.identity import TenantRepository
from app.repositories.tax_refund import TaxRefundRepository
from app.services.tax_refund_service import TaxRefundRepositories, TaxRefundService


def get_tax_refund_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
) -> TaxRefundService:
    """Refund claims of unutilised tax credit and the calculator: finance data, recorded only."""
    return TaxRefundService(
        ctx,
        TaxRefundRepositories(
            claims=TaxRefundRepository(db),
            entities=LegalEntityRepository(db),
            tenants=TenantRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
        ),
    )
