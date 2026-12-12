"""Problem codes of the landed cost of an import shipment (#103, BM-119, SHP-23).

Raise site: `app/services/import_side/landed_cost_service.py` (`LandedCostService.get`).
"""

from __future__ import annotations

from typing import Final

from app.core.problem_codes import ProblemCode

LANDED_COST_NOT_IMPORT: Final = ProblemCode(
    "landed_cost_not_import",
    409,
    "Landed cost is for import shipments; this shipment is not an import.",
)
LANDED_COST_BASIS_MISSING: Final = ProblemCode(
    "landed_cost_basis_missing",
    422,
    "Some lines have no figure for the basis the costs are spread by.",
    {"basis": "weight", "line_nos": [2, 3]},
)
LANDED_COST_MIXED_UNITS: Final = ProblemCode(
    "landed_cost_mixed_units",
    422,
    "The line quantities are in units that don't convert to one another.",
    {"units": ["C62", "KGM"]},
)
