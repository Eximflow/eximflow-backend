"""Copy of the dated tariff lookup (ADR 0084 amendment)."""

from __future__ import annotations

from app.core.localization import localize_groups

TARIFF_LOOKUP: dict[str, str] = {
    "off": "Tariff lookup by date is not available yet.",
    "bad_prefix": "Enter at least the first {digits} digits of the code, digits only.",
    "classification_off": "HS classification is not available yet.",
}

localize_groups(globals())
