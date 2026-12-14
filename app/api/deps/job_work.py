"""#301 job work (ADR 0414)

Moved from `app/api/deps.py` by #799; unchanged."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import DB, get_current_user, get_numbering_service, get_tenant_context
from app.core.access_policy import FieldClass, SensitiveResource, field_visible
from app.core.tenancy import TenantContext
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.buying import BuyingRepositories
from app.repositories.identity import TenantRepository
from app.repositories.job_work import JobWorkRepository
from app.repositories.payments import FxRateRepository
from app.repositories.reliability import TimerRepository
from app.schemas.auth import CurrentUser
from app.services.job_work_service import JobWorkRepositories, JobWorkService
from app.services.stock_service import JobWorkStock


async def get_job_work_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    current: CurrentUser = Depends(get_current_user),
) -> JobWorkService:
    """Job work orders: material leaves and comes back through the stock ledger (ADR 0140);
    costs follow the purchase-order cost rule (ADR 0025)."""
    numbering = await get_numbering_service(db, ctx)
    costs_visible = field_visible(current.policy, FieldClass.COST, SensitiveResource.PURCHASE_ORDER)
    return JobWorkService(
        ctx,
        JobWorkRepositories(
            orders=JobWorkRepository(db),
            tenants=TenantRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
            timers=TimerRepository(db),
            fx_rates=FxRateRepository(db),
        ),
        numbering,
        JobWorkStock(
            ctx,
            BuyingRepositories.on(db),
            numbering,
            costs_visible=costs_visible,
        ),
        permissions=frozenset(current.permissions),
        costs_visible=costs_visible,
    )
