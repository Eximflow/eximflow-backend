from __future__ import annotations

from app.core.config import get_settings
from app.core.copy.tariff_lookup import TARIFF_LOOKUP
from app.core.exceptions import NotFoundError


def require_hs_classification() -> None:
    """404 until HS classification is switched on (`AI_HS_CLASSIFICATION_ENABLED`)."""
    if not get_settings().ai_hs_classification_enabled:
        raise NotFoundError(TARIFF_LOOKUP["classification_off"])
