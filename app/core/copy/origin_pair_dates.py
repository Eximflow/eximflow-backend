"""#941 per-pair entry into force (ADR 0287 amendment)."""

from __future__ import annotations

from app.core.copy.fta_origin_worksheets import ORIGIN

ORIGIN.update(
    {
        "origin_pair_not_in_force": (
            "{agreement} isn't in force between {exporter} and {importer}. A preference can't be"
            " claimed under it for this trade."
        ),
    }
)

# The group above is already wrapped by its own module; this wraps any group defined here.
from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
