"""A national tariff line with the dates it is in force (ADR 0084 amendment)."""

from __future__ import annotations

from datetime import date

from pydantic import Field

from app.schemas.reference import TariffLineRead


class DatedTariffLineRead(TariffLineRead):
    valid_from: date = Field(description="First day we have confirmed the line in force.")
    valid_to: date | None = Field(description="Last day in force; null while it still is.")
