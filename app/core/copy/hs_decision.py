"""Copy of HS classification decisions (ADR 0084 amendment 2)."""

from __future__ import annotations

from app.core.localization import localize_groups

HS_DECISION: dict[str, str] = {
    "run_not_found": "We couldn't find this suggestion for the product. Reload and try again.",
    "run_country_mismatch": "This suggestion is for {country}. Decide it for the same country.",
    "run_date_mismatch": "This suggestion is for {date}. Decide it for the same date, or ask again.",
    "run_stale": "The product changed after this suggestion was made. Ask for a new suggestion.",
    "already_rejected": "This suggestion was already rejected.",
    "code_not_offered": (
        "{code} isn't one of the suggested codes. To use another code, correct the suggestion."
    ),
    "code_not_full": "{code} isn't a full {schedule} export code: {message}",
    "code_not_in_force": "{code} isn't a tariff line of {country} in force on {date}.",
    "code_unconfirmed": (
        "We hold no tariff lines of {country} under {hs6}, so we can't confirm {code}. "
        "Check it in the official schedule and enter it by hand on the Classification tab."
    ),
}

localize_groups(globals())
