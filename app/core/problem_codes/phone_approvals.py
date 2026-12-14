"""Problem codes of approvals from the phone (#125, ADR 0210 §7).

Raise sites: `app/services/phone_approval_service.py`.
"""

from __future__ import annotations

from typing import Final

from app.core.config import Settings
from app.core.problem_codes import ProblemCode

# The configured default (deterministic in the OpenAPI contract, whatever the environment says).
_MAX_AGE: Final = Settings.model_fields["phone_step_up_max_age_minutes"].default

NOT_PHONE_ELIGIBLE: Final = ProblemCode(
    "not_phone_eligible",
    409,
    "The approval can't be decided from the phone (bank details, payments, filings, deletion).",
)
PHONE_TOKEN_INVALID: Final = ProblemCode(
    "phone_token_invalid",
    409,
    "The step-up link is unknown, expired, already used or for someone else.",
)
PHONE_STEP_UP_REQUIRED: Final = ProblemCode(
    "phone_step_up_required",
    403,
    "Deciding through a step-up link needs a second factor verified in the last few minutes.",
    {"max_age_minutes": _MAX_AGE},
)
