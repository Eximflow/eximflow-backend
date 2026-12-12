"""Origin worksheets and trade agreements (ORG-01, ADR 0287).

Amounts are strings (`Decimal4` out, never floats in). Every input is in the price currency: the
person converts in v1 (422 `origin_input_currency_mismatch` otherwise, from the service). HS codes
may be sent with dots or spaces (`2905.11`); they are stored as digits.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from typing import Annotated, Self

from pydantic import BaseModel, BeforeValidator, Field, StringConstraints, model_validator

from app.core.rules_constants import FactStatus

# Re-exported for the endpoints (which never import rules or models directly).
from app.rules.origin.model import HsEdition as HsEdition
from app.rules.origin.model import OriginResult as OriginResult
from app.rules.origin.model import OriginStatus as OriginStatus
from app.rules.origin.model import PriceBasis as PriceBasis
from app.rules.origin.model import RvcMethod as RvcMethod
from app.schemas.common import CurrencyCode, Decimal4, StrictModel
from app.schemas.money import Money, MoneyOrZero


def _digits(value: object) -> object:
    return re.sub(r"[\s.\-]", "", value) if isinstance(value, str) else value


def _upper(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


# The product's classification: at least the 6-digit subheading.
ProductHs = Annotated[str, BeforeValidator(_digits), StringConstraints(pattern=r"^\d{6,12}$")]
InputHs = Annotated[str, BeforeValidator(_digits), StringConstraints(pattern=r"^\d{4,12}$")]
Country = Annotated[str, BeforeValidator(_upper), StringConstraints(pattern=r"^[A-Z]{2}$")]
AgreementCodeIn = Annotated[
    str, BeforeValidator(_upper), StringConstraints(min_length=1, max_length=32)
]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Inputs = Annotated[list["OriginInput"], Field(max_length=200)]


class OriginInput(StrictModel):
    """One material in the bill of materials."""

    description: Description
    hs_code: InputHs
    # Where the material originates (ISO 3166-1 alpha-2); null when unknown, which counts as
    # non-originating.
    origin: Country | None = None
    value: MoneyOrZero
    # Must equal the price currency; omitted means the price currency.
    currency: CurrencyCode | None = None
    supplier_party_id: uuid.UUID | None = None
    # A document of this workspace backing the input's origin (a supplier's declaration).
    evidence_document_id: uuid.UUID | None = None


class OriginWorksheetCreate(StrictModel):
    agreement_code: AgreementCodeIn
    # Defaults to the product's HS code.
    hs_code: ProductHs | None = None
    price_basis: PriceBasis
    price_amount: Money
    price_currency: CurrencyCode
    inputs: Inputs = Field(default_factory=list)
    # Defaults to today in the workspace's time zone.
    valid_from: date | None = None
    valid_to: date | None = None
    # The trading pair (alpha-2; must be parties of the agreement). The exporter defaults to the
    # workspace's country when that is a party. Required when the agreement entered into force on
    # different dates for different parties.
    exporting_country: Country | None = None
    importing_country: Country | None = None


_REQUIRED = (
    "agreement_code",
    "hs_code",
    "price_basis",
    "price_amount",
    "price_currency",
    "inputs",
    "valid_from",
)


class OriginWorksheetUpdate(StrictModel):
    """PATCH: only the fields sent change (`inputs` replaces the whole list); the result is
    recomputed. Only `valid_to`, `exporting_country` and `importing_country` can be cleared with
    null."""

    agreement_code: AgreementCodeIn | None = None
    hs_code: ProductHs | None = None
    price_basis: PriceBasis | None = None
    price_amount: Money | None = None
    price_currency: CurrencyCode | None = None
    inputs: Inputs | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    exporting_country: Country | None = None
    importing_country: Country | None = None

    @model_validator(mode="after")
    def _no_null_for_required(self) -> Self:
        nulls = [f for f in _REQUIRED if f in self.model_fields_set and getattr(self, f) is None]
        if nulls:
            raise ValueError(f"{', '.join(nulls)} can't be cleared")
        return self


class OriginInputRead(BaseModel):
    description: str
    hs_code: str
    origin: str | None
    value: Decimal4
    currency: str
    supplier_party_id: uuid.UUID | None = None
    evidence_document_id: uuid.UUID | None = None


class OriginWorksheetRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    agreement_code: str
    # Null when the agreement is no longer offered.
    agreement_name: str | None
    hs_code: str
    price_basis: PriceBasis
    price_amount: Decimal4
    price_currency: str
    inputs: list[OriginInputRead]
    result: OriginResult
    result_status: OriginStatus
    valid_from: date
    valid_to: date | None
    exporting_country: str | None
    importing_country: str | None
    # Confirmed by a person: edits create the next revision.
    locked: bool
    confirmed_at: datetime | None
    decided_by: uuid.UUID | None
    supersedes_id: uuid.UUID | None
    revision_no: int
    archived_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    created_by: uuid.UUID | None
    updated_by: uuid.UUID | None


class OriginAgreementRead(BaseModel):
    code: str
    name: str
    # ISO 3166-1 alpha-2 codes or region codes (`EU`).
    parties: list[str]
    # The ISO alpha-2 countries of `parties`, regions expanded (`EU` -> its member states),
    # sorted: the values `exporting_country` / `importing_country` accept.
    party_countries: list[str]
    cumulation: list[str]
    effective_from: date
    de_minimis_pct: str
    rvc_method: RvcMethod
    # `to_verify` until a qualified person checked the agreement's data against its source.
    status: FactStatus
    # The price bases a worksheet may use; on FOB, RVC thresholds rise by `fob_rvc_uplift_pct`.
    price_bases: list[PriceBasis]
    fob_rvc_uplift_pct: str
    # Per-party entry into force (null = not in force for that party); unlisted parties use
    # `effective_from`.
    party_entry_into_force: dict[str, date | None]
    # Entry into force between two parties ("GB-JP"; null = not in force between them);
    # checked before the per-party dates.
    pair_entry_into_force: dict[str, date | None]
    # The HS edition the agreement's rules are written in (#943); worksheet codes are HS 2022,
    # and one amended since this edition is refused (422 `origin_hs_edition_changed`).
    hs_edition: HsEdition
    # HS chapters (2 digits, sorted) whose products get no value de minimis (#944): the agreement
    # gives them weight-based textile tolerances, which aren't applied.
    de_minimis_excluded_chapters: list[str]
