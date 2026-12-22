from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import DB, get_product_catalog_service, get_tenant_context
from app.core.tenancy import TenantContext
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.hs_decision import HsDecisionRepository, HsRunReader
from app.repositories.product import ProductRepository
from app.repositories.product_catalog import ProductClassificationRepository
from app.repositories.reference import TariffRepository
from app.services.hs_decision_service import HsDecisionService
from app.services.product_catalog_service import ProductCatalogService


def get_hs_decision_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    catalog: ProductCatalogService = Depends(get_product_catalog_service),
) -> HsDecisionService:
    return HsDecisionService(
        ctx,
        products=ProductRepository(db),
        classifications=ProductClassificationRepository(db),
        catalog=catalog,
        runs=HsRunReader(db),
        decisions=HsDecisionRepository(db),
        lines=TariffRepository(db),
        audit=AuditRepository(db),
        events=EventRepository(db),
    )
