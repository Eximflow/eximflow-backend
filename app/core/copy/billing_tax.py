"""#224 billing tax: errors when EximFlow's own invoice tax can't be decided (ADR 0437)."""

from __future__ import annotations

from typing import Final

BILLING_TAX: Final[dict[str, str]] = {
    "tax_rules_missing": (
        "There are no tax rules for invoices issued from {country}, so no tax invoice can be "
        "issued."
    ),
    "seller_incomplete": (
        "The seller details for tax invoices are incomplete ({missing}). Set them before issuing "
        "a tax invoice."
    ),
    "unknown_currency": "{currency} isn't a currency we can invoice in.",
    "net_invalid": (
        "The invoice's net amount must be zero or more, with at most {digits} decimal places in "
        "{currency}."
    ),
}

from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
