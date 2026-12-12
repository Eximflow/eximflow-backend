"""#169 regulatory watch: regulator pages EximFlow staff watch, and what changed on them."""

from __future__ import annotations

from typing import Final

from app.core.copy.ai_runs_api import AI_RUN_TASK_SUMMARIES
from app.core.copy.base import (
    AI_FEATURE_DESCRIPTIONS,
    AI_FEATURE_MANUAL,
    AI_FEATURE_NAMES,
    TIMER_KIND_LABELS,
)

AI_FEATURE_NAMES.update({"regulatory_watch": "Regulatory watch"})
AI_FEATURE_DESCRIPTIONS.update(
    {
        "regulatory_watch": (
            "EximFlow staff only: reads changes on regulators' pages and proposes country-pack "
            "updates, each with a verbatim quote and its source. A person reviews every proposal; "
            "AI never changes a pack."
        ),
    }
)
AI_FEATURE_MANUAL.update(
    {
        "regulatory_watch": "Review each changed source page and enter pack changes by hand.",
    }
)
AI_RUN_TASK_SUMMARIES.update(
    {
        "reg_relevance": "Checked whether a regulator's page change affects pack data",
        "reg_change_extract": "Proposed a country-pack change from a regulator's page",
    }
)
TIMER_KIND_LABELS.update(
    {
        "regwatch.check": "a regulator page check",
        "regwatch.collect": "a regulatory-watch reading in progress",
    }
)

REG_SOURCES: Final[dict[str, str]] = {
    "not_found": "We couldn't find that source.",
    "duplicate": "This pack already watches that address.",
    "url_unsafe": (
        "This address can't be watched: use a public https address without a user name or password."
    ),
    "unknown_pack": "There is no country pack {pack}.",
    "empty_patch": "Send at least one field to change.",
    "schedule_hourly": "Every hour",
    "schedule_hours": "Every {hours} hours",
    "schedule_daily": "Daily",
    "schedule_days": "Every {days} days",
}

# Shown with a proposal: what the second model (another family) read.
REG_SECOND_OPINION: Final[dict[str, str]] = {
    "missing": "No second reading was available.",
    "no_change": "The second model found no change to this value.",
    "differs": "The second model read a different value or date.",
}


# Same wrapping as every copy module (#799).
from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
