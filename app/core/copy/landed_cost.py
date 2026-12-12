"""#103 landed cost of an import shipment (BM-119).

The word for an AI program never appears here."""

from __future__ import annotations

from typing import Final

LANDED_COST: Final[dict[str, str]] = {
    "not_import": "Landed cost is for import shipments. This shipment is not an import.",
    "basis_missing": (
        "We can't spread the costs by {basis}: line {lines} has no {basis}. Add it to the "
        "shipment lines or pick another basis."
    ),
    "mixed_units": (
        "We can't spread the costs by quantity: the lines are counted in units that don't "
        "convert to one another ({units}). Spread by value or gross weight instead."
    ),
    "costs_hidden": "Your role can't see what we pay suppliers, so it can't see landed cost.",
}

from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
