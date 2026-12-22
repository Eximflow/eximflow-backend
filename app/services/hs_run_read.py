"""A stored HS classification run as the API answers it (ADR 0084 amendment 2)."""

from __future__ import annotations

from typing import Final

from app.models.hs_classification import HsClassificationRun
from app.schemas.hs_classification import HsRunRead

# Copy per `reason`; a reason without copy reads as null.
_MESSAGES: Final[dict[str, str]] = {}


def run_read(run: HsClassificationRun) -> HsRunRead:
    """Rebuilt from the row alone: options keep the tariff lines as they stood when offered."""
    return HsRunRead.model_validate(
        {
            "id": run.id,
            "product_id": run.product_id,
            "country": run.country,
            "classified_on": run.classified_on,
            "state": run.state,
            "reason": run.reason,
            "message": _MESSAGES.get(run.reason) if run.reason else None,
            "facts": run.facts,
            "options": run.options,
            "question": run.question,
            "created_at": run.created_at,
        }
    )
