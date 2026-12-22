"""National tariff lines in force on a date (ADR 0084 amendment): the lookup HS suggestions are
checked against.

Deterministic, no model. A partial code answers the full national codes under it, never itself, so
a prefix can be searched but not picked. Off (404) until HS classification is switched on
(`AI_HS_CLASSIFICATION_ENABLED`); the undated search `GET /reference/tariff/{country}` is unchanged.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Final

from app.core.copy.tariff_lookup import TARIFF_LOOKUP
from app.core.exceptions import NotFoundError, UnprocessableError
from app.repositories.reference import TariffRepository
from app.schemas.pagination import Page
from app.schemas.tariff_lookup import DatedTariffLineRead
from app.validators.hs import format_hs_code

MIN_PREFIX: Final = 4  # a heading: shorter prefixes list whole chapters


async def refused_codes(
    lines: TariffRepository, country: str, codes: Sequence[str], on: date
) -> set[str]:
    """The codes our tariff data shows are not lines in force on `on`: their HS-6 subheading is
    loaded, but the code is not in it on that date (invented, withdrawn or not yet in force).
    A code whose subheading is not loaded can't be judged and is not in the answer."""
    if not codes:
        return set()
    held = await lines.held_subheadings(country, sorted({c[:6] for c in codes}))
    in_force = await lines.in_force(country, codes, on)
    return {c for c in codes if c[:6] in held and c not in in_force}


class TariffLookupService:
    def __init__(self, lines: TariffRepository, *, enabled: bool) -> None:
        self._lines = lines
        self._enabled = enabled

    async def lines_on(
        self,
        country: str,
        *,
        prefix: str,
        on: date,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[DatedTariffLineRead]:
        if not self._enabled:
            raise NotFoundError(TARIFF_LOOKUP["off"])
        digits = "".join(ch for ch in prefix if ch not in ". ")
        if not (digits.isascii() and digits.isdigit() and len(digits) >= MIN_PREFIX):
            raise UnprocessableError(
                TARIFF_LOOKUP["bad_prefix"].format(digits=MIN_PREFIX),
                details={"code": "tariff_prefix_invalid", "field": "prefix"},
            )
        rows, next_cursor = await self._lines.under_prefix(
            country=country.upper(), prefix=digits, on=on, cursor=cursor, limit=limit
        )
        return Page[DatedTariffLineRead](
            items=[
                DatedTariffLineRead(
                    country=r.country,
                    code=r.code,
                    formatted=format_hs_code(r.code),
                    schedule=r.schedule,
                    hs6=r.hs6,
                    description=r.description,
                    unit=r.unit,
                    edition=r.edition,
                    valid_from=r.valid_from,
                    valid_to=r.valid_to,
                )
                for r in rows
            ],
            next_cursor=next_cursor,
        )
