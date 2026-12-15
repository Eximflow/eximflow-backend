"""#41 deadlines calendar (CAL-01)

Moved from `app/core/copy.py` by #799; unchanged."""

from __future__ import annotations

from typing import Final

CALENDAR: Final[dict[str, str]] = {
    "cutoff_si": "SI cut-off",
    "cutoff_vgm": "VGM cut-off",
    "cutoff_dg": "DG cut-off",
    "cutoff_cy": "CY cut-off",
    "cutoff_doc": "Doc cut-off",
    "etd": "ETD",
    "eta": "ETA",
    "guarantee_expiry": "Bank guarantee expiry",
    "bank_maturity": "Bank submission maturity",
    "lc_expiry": "LC expiry",
    "lc_presentation": "LC last presentation day",
    "realisation_due": "Realisation due",
    "payment_due": "Payment due",
    "licence_expiry": "Licence expiry",
    "certificate_expiry": "Certificate expiry",
    "task_due": "Task due",
    "calendar_range_too_long": "Ask for at most {days} days at a time.",
    "calendar_range_invalid": "The end of the range must be after its start.",
}


# copy.py wrapped every group defined before #338's block for localisation there; each of those
# modules wraps its own groups, so later modules import the wrapped objects (#799).
from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
