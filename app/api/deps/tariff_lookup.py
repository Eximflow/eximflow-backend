from __future__ import annotations

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import get_reference_db
from app.core.config import get_settings
from app.repositories.reference import TariffRepository
from app.services.tariff_lookup_service import TariffLookupService


def get_tariff_lookup_service(
    db: AsyncSession = Depends(get_reference_db),
) -> TariffLookupService:
    return TariffLookupService(
        TariffRepository(db), enabled=get_settings().ai_hs_classification_enabled
    )
