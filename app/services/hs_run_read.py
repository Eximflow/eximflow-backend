"""A stored HS suggestion as the API returns it, rebuilt from its row alone (ADR 0084 amendment 2):
what a person saw is what was saved, whatever the tariff or the product says since."""

from __future__ import annotations

from app.core.copy.hs_suggestion import HS_SUGGESTION
from app.models.hs_classification import HsClassificationRun
from app.schemas.hs_classification import HsRunRead


def run_read(run: HsClassificationRun) -> HsRunRead:
    return HsRunRead.model_validate(
        {
            "id": run.id,
            "product_id": run.product_id,
            "country": run.country,
            "classified_on": run.classified_on,
            "state": run.state,
            "reason": run.reason,
            "message": HS_SUGGESTION[run.reason] if run.reason is not None else None,
            "facts": run.facts,
            "options": run.options,
            "question": run.question,
            "created_at": run.created_at,
        }
    )
