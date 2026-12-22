"""Copy of HS code suggestions (ADR 0084 amendment 2)."""

from __future__ import annotations

from app.core.copy.ai_runs_api import AI_RUN_TASK_SUMMARIES
from app.core.localization import localize_groups

# One per unresolved reason; each names the manual way.
HS_SUGGESTION: dict[str, str] = {
    "no_product_facts": (
        "This product has no name or description to classify by. Add one and ask again, or enter "
        "the code yourself on the Classification tab."
    ),
    "country_not_loaded": (
        "We hold no tariff lines for this country on this date. Enter the code yourself on the "
        "Classification tab."
    ),
    "no_suitable_line": (
        "None of the tariff lines we hold fits what is stated about this product. Add more detail "
        "and ask again, or enter the code yourself on the Classification tab."
    ),
    "suggestion_unavailable": (
        "Suggestions are not available right now. Try again later, or enter the code yourself on "
        "the Classification tab."
    ),
}
AI_RUN_TASK_SUMMARIES["hs_rank"] = "Compared tariff lines for a product"

localize_groups(globals())
