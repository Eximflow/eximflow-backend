"""#909 money at risk: the `scrip_sale_unpaid` kind (an overdue unpaid or part-paid scrip sale),
its action and its sentences. Extends the #661 groups."""

from __future__ import annotations

from app.core.copy.money_at_risk import (
    MONEY_AT_RISK_ACTION_LABELS,
    MONEY_AT_RISK_EXPLANATIONS,
    MONEY_AT_RISK_KIND_LABELS,
)
from app.core.copy.money_at_risk_ai import MONEY_AT_RISK_DRAFTS

MONEY_AT_RISK_KIND_LABELS.update({"scrip_sale_unpaid": "Scrip sales not paid"})
MONEY_AT_RISK_ACTION_LABELS.update({"chase_scrip_buyer": "Chase the scrip buyer"})
# Params: {amount} (what the buyer still owes), {number}, {customer}, {date} (the due date), {when}.
MONEY_AT_RISK_EXPLANATIONS.update(
    {
        "scrip_sale_unpaid": (
            "{amount} for scrip {number} sold to {customer} was due on {date} ({when}) and is "
            "still not paid. Chase the buyer."
        ),
    }
)

# The manual twin of the AI draft (#671) for this action: a message to the buyer.
MONEY_AT_RISK_DRAFTS.update(
    {
        "chase_scrip_buyer": {
            "subject": "Payment for scrip {ref}",
            "body": (
                "Dear {party},\n\n{amount} for scrip {ref} was due on {date} and is still "
                "unpaid. Please let us know today when the payment will be made.\n\n"
                "Kind regards,\n{company}"
            ),
        }
    }
)


# Wrap this module's groups for localisation (#799).
from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
