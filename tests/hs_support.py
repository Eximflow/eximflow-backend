"""The shipped tariff lines in memory, for hermetic HS suggestion tests (ADR 0084 amendment 2)."""

from __future__ import annotations

from datetime import date
from functools import lru_cache

from app.rules.hs_candidates import TariffCandidate
from app.seed.reference import DATASETS, read_rows


@lru_cache
def shipped_lines() -> tuple[TariffCandidate, ...]:
    rows = {
        name: [r.to_record() for r in read_rows(next(d for d in DATASETS if d.table == name))]
        for name in ("hs_headings", "tariff_lines")
    }
    headings = {str(h["code"]): str(h["description"]) for h in rows["hs_headings"]}
    return tuple(
        TariffCandidate(
            hs6=str(r["code"])[:6],
            heading=headings[str(r["code"])[:4]],
            **{k: v for k, v in r.items() if k != "hs6"},  # type: ignore[arg-type]
        )
        for r in rows["tariff_lines"]
    )


def in_force(on: date, country: str = "IN") -> list[TariffCandidate]:
    return [
        c
        for c in shipped_lines()
        if c.country == country and c.valid_from <= on and (c.valid_to is None or c.valid_to >= on)
    ]
