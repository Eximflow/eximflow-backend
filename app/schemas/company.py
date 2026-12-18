"""Company profile, registrations, bank accounts and payment terms (SET-02/03/04/10, ONB-01/02;
ADR 0078/0079)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core import copy
from app.core.access_constants import (
    BankAccountKind,
    BankVerificationMethod,
    BankVerificationStatus,
    PaymentTermKind,
    PaymentTermTrigger,
    RegistrationStatus,
)
from app.core.payment_terms import TermComponent, components_problem
from app.core.refund_account_constants import RefundAccountStatus
from app.schemas.common import (
    CountryCode,
    CurrencyCode,
    DecimalIn,
    Name,
    ShortText,
    StrictModel,
)
from app.schemas.statement_rule import StatementCsvRule

# ---------------------------------------------------------------- profile


class Address(StrictModel):
    line1: Name
    line2: Name | None = None
    city: ShortText
    region: ShortText | None = None
    postal_code: Annotated[str, Field(max_length=32)] | None = None
    country: CountryCode


class SignatoryIn(StrictModel):
    id: uuid.UUID | None = None
    name: ShortText
    designation: ShortText
    # When the signatory is a member, documents carry that member's uploaded signature.
    membership_id: uuid.UUID | None = None
    is_default: bool = False


class Signatory(BaseModel):
    id: uuid.UUID
    name: str
    designation: str
    membership_id: uuid.UUID | None = None
    is_default: bool = False
    has_signature: bool = False


class BrandImageRead(BaseModel):
    kind: str
    mime_type: str
    width: int
    height: int
    url: str


class BrandRead(BaseModel):
    logo: BrandImageRead | None
    letterhead: BrandImageRead | None


# ---------------------------------------------------------------- registrations

RegNumber = Annotated[str, Field(min_length=1, max_length=80)]


class RegistrationTypeRead(BaseModel):
    code: str
    name: str
    hint: str
    expires: bool
    multiple: bool
    on_trade_documents: bool


class RegistrationTypes(BaseModel):
    country: str
    pack: str
    types: list[RegistrationTypeRead]


class _RegistrationDates(StrictModel):
    valid_from: date | None = None
    valid_to: date | None = None

    @model_validator(mode="after")
    def _order(self) -> _RegistrationDates:
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError(copy.COMPANY["registration_dates"])
        return self


class RegistrationCreate(_RegistrationDates):
    type_code: Annotated[str, Field(min_length=2, max_length=32)]
    number: RegNumber
    # The jurisdiction that issued it; default: the workspace's country.
    country: CountryCode | None = None
    issuer: ShortText | None = None
    scope: ShortText | None = None
    document_id: uuid.UUID | None = None
    # Default: the pack's choice for this type (IEC and GSTIN print; AD codes don't).
    print_on_documents: bool | None = None
    # Make it the entity's primary registration of its type; clears the previous one.
    is_primary: bool = False
    notes: Annotated[str, Field(max_length=2000)] | None = None
    # The legal entity that holds it (default: the location's entity, else the caller's) and the
    # branch, plant or warehouse it belongs to (ADR 0130). With a location, the country defaults
    # to the location's and the number is validated by that country's pack.
    entity_id: uuid.UUID | None = None
    location_id: uuid.UUID | None = None

    @field_validator("type_code")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


class RegistrationUpdate(_RegistrationDates):
    number: RegNumber | None = None
    issuer: ShortText | None = None
    scope: ShortText | None = None
    document_id: uuid.UUID | None = None
    print_on_documents: bool | None = None
    is_primary: bool | None = None
    notes: Annotated[str, Field(max_length=2000)] | None = None

    @model_validator(mode="after")
    def _number_stays_set(self) -> RegistrationUpdate:
        if "number" in self.model_fields_set and self.number is None:
            raise ValueError("number can't be empty.")
        return self


class RegistrationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    country: str
    type_code: str
    type_name: str = ""
    number: str
    issuer: str | None
    scope: str | None
    valid_from: date | None
    valid_to: date | None
    status: RegistrationStatus = RegistrationStatus.ACTIVE
    days_to_expiry: int | None = None
    document_id: uuid.UUID | None
    print_on_documents: bool
    is_primary: bool = False
    notes: str | None
    # A warning-level finding of the pack validator (e.g. an unofficial check digit).
    warning: str | None = None
    entity_id: uuid.UUID | None = None
    location_id: uuid.UUID | None = None
    archived_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------- bank accounts

BankText = Annotated[str, Field(min_length=1, max_length=300)]
BankCode = Annotated[str, Field(min_length=1, max_length=64)]


class _BankFields(StrictModel):
    label: ShortText | None = None
    currency: CurrencyCode | None = None
    country: CountryCode | None = None
    account_holder: BankText | None = None
    bank_name: BankText | None = None
    bank_address: Annotated[str, Field(max_length=500)] | None = None
    account_number: BankCode | None = None
    iban: BankCode | None = None
    swift_bic: Annotated[str, Field(min_length=8, max_length=16)] | None = None
    routing_code: BankCode | None = None
    # IFSC, ABA, SORT, BSB, TRANSIT, CNAPS, CLABE...
    routing_type: Annotated[str, Field(pattern=r"^[A-Z0-9_]{2,16}$")] | None = None
    intermediary_bank: BankText | None = None
    intermediary_swift: Annotated[str, Field(min_length=8, max_length=16)] | None = None
    is_default: bool | None = None


class _BankCreate(_BankFields):
    label: ShortText
    currency: CurrencyCode
    country: CountryCode
    account_holder: BankText
    bank_name: BankText
    is_default: bool = False


class CompanyBankAccountCreate(_BankCreate):
    kind: BankAccountKind = BankAccountKind.CURRENT
    ad_code: BankCode | None = None
    # The legal entity that holds it (default: the caller's entity, else the default one).
    entity_id: uuid.UUID | None = None
    # --- #883 bank advice chase
    # The bank party behind the account (a live party with role `bank`).
    bank_party_id: uuid.UUID | None = None
    # --- end #883


class CompanyBankAccountUpdate(_BankFields):
    kind: BankAccountKind | None = None
    ad_code: BankCode | None = None
    # --- #883 bank advice chase
    # The bank party behind the account; an explicit null clears it.
    bank_party_id: uuid.UUID | None = None
    # --- end #883

    @model_validator(mode="after")
    def _required_stay_set(self) -> CompanyBankAccountUpdate:
        _required(self, ("label", "currency", "country", "account_holder", "bank_name", "kind"))
        return self


class PartyBankAccountCreate(_BankCreate):
    pass


class PartyBankAccountUpdate(_BankFields):
    @model_validator(mode="after")
    def _required_stay_set(self) -> PartyBankAccountUpdate:
        _required(self, ("label", "currency", "country", "account_holder", "bank_name"))
        return self


def _required(model: BaseModel, names: tuple[str, ...]) -> None:
    for name in names:
        if name in model.model_fields_set and getattr(model, name) is None:
            raise ValueError(f"{name} can't be empty.")


class _BankRead(BaseModel):
    id: uuid.UUID
    label: str
    currency: str
    country: str
    account_holder: str
    bank_name: str
    bank_address: str | None
    # Full values only for people who may see them (owner, finance); masked otherwise.
    account_number: str | None
    iban: str | None
    swift_bic: str | None
    routing_code: str | None
    routing_type: str | None
    intermediary_bank: str | None
    intermediary_swift: str | None
    account_last4: str | None
    masked: bool
    is_default: bool
    archived_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime


class CompanyBankAccountRead(_BankRead):
    kind: BankAccountKind
    ad_code: str | None
    entity_id: uuid.UUID | None = None
    # --- #880 refund account: what a person saw on the authority's portal (IN: ICEGATE / PFMS);
    # set through PUT /bank-accounts/{id}/refund-status, never through create / update.
    refund_account_status: RefundAccountStatus = RefundAccountStatus.NONE
    refund_account_checked_on: date | None = None
    refund_account_note: str | None = None
    # --- end #880
    # --- #883 bank advice chase
    bank_party_id: uuid.UUID | None = None
    # --- end #883
    # --- #266 statement column rules: set through PUT /bank-accounts/{id}/statement-rule
    statement_csv_rule: StatementCsvRule | None = None
    # --- end #266


class PartyBankAccountRead(_BankRead):
    created_by: uuid.UUID | None
    party_id: uuid.UUID
    verification_status: BankVerificationStatus
    verified_by: uuid.UUID | None
    verified_at: datetime | None
    verification_method: BankVerificationMethod | None
    verification_note: str | None
    details_changed_by: uuid.UUID
    details_changed_at: datetime
    cooling_ends_at: datetime
    # Changed within the cooling period: payments wait even when verified.
    recently_changed: bool
    # Payments may go to this account now.
    payable: bool


class BankVerify(StrictModel):
    method: BankVerificationMethod
    # e.g. "Called +49 30 ... from the supplier master on 2 Dec, spoke to accounts".
    note: Annotated[str, Field(min_length=3, max_length=500)]


# ---------------------------------------------------------------- payment terms


class PaymentTermComponentIn(StrictModel):
    kind: PaymentTermKind
    percent: Annotated[DecimalIn, Field(gt=0, le=100, decimal_places=4)]
    days: Annotated[int, Field(ge=1, le=720)] | None = None
    trigger: PaymentTermTrigger | None = None
    label: Annotated[str, Field(min_length=1, max_length=200)] | None = None

    def to_component(self) -> TermComponent:
        return TermComponent(self.kind, self.percent, self.days, self.trigger, self.label)


Components = Annotated[list[PaymentTermComponentIn], Field(min_length=1, max_length=10)]


def _check_components(components: list[PaymentTermComponentIn] | None) -> None:
    if components is None:
        return
    problem = components_problem([c.to_component() for c in components])
    if problem is not None:
        raise ValueError(copy.PAYMENT_TERMS[problem])


class PaymentTermCreate(StrictModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    components: Components
    # Your own wording; generated from the components when omitted.
    description: Annotated[str, Field(min_length=1, max_length=500)] | None = None

    @model_validator(mode="after")
    def _valid(self) -> PaymentTermCreate:
        _check_components(self.components)
        return self


class PaymentTermUpdate(StrictModel):
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    components: Components | None = None
    description: Annotated[str, Field(min_length=1, max_length=500)] | None = None

    @model_validator(mode="after")
    def _valid(self) -> PaymentTermUpdate:
        _required(self, ("name", "components"))
        _check_components(self.components)
        return self


class PaymentTermComponentRead(BaseModel):
    kind: PaymentTermKind
    percent: str
    days: int | None
    trigger: PaymentTermTrigger | None
    label: str | None


class PaymentTermRead(BaseModel):
    id: uuid.UUID
    name: str
    components: list[PaymentTermComponentRead]
    description: str
    advance_percent: str
    credit_days: int | None
    archived_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime


class PaymentTermSnapshot(BaseModel):
    """What a quotation or order keeps of its payment term (ADR 0078)."""

    id: uuid.UUID
    name: str
    description: str
    components: list[PaymentTermComponentRead]
    version: int
    taken_at: datetime


def snapshot_dict(snapshot: PaymentTermSnapshot) -> dict[str, Any]:
    return snapshot.model_dump(mode="json")
