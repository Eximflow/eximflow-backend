"""Tax on EximFlow's own subscription invoices (#224, ADR 0437): the shapes a seller's pack uses
to say how its own services are taxed, and the destination notes for EximFlow's operations team.

Two kinds of data meet here, both unverified until the owner's chartered accountant confirms them:

- **Seller rules** (`OwnServicesRules`): the pack of the country EximFlow sells from decides, for
  one buyer, the treatment (its tax components and rates, the legend, the buyer id the invoice must
  carry, the place of supply, the service code candidates) and the facts it used. Today only the
  India pack has them (`app/packs/in_/own_services.py`); `own_services_rules` finds them by pack
  code and returns None for every other seller, so the core never guesses a default tax.
- **Destination notes** (`DestinationNote`): places where a foreign seller of digital services to
  businesses may still have to register, or where the buyer self-accounts for the tax. They only
  raise flags for EximFlow's operations team; they never block an invoice. They live here, not in
  the destination packs, so the packs stay untouched (ticket #224 §3).

Pure data and functions: this module imports only `app.core` and `app.packs.facts`.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol

from app.packs.facts import (
    CODE,
    ISO_COUNTRY,
    PackFact,
    Provenance,
    _code,
    _text,
    _unique,
    to_verify,
)

# Flags for EximFlow's operations team (never a blocked invoice).
FLAG_REGISTRATION_REVIEW: Final = "registration_review"
FLAG_BUYER_TAX_ID_MISSING: Final = "buyer_tax_id_missing"
FLAG_EXPORT_CONDITIONS_CHECK: Final = "export_conditions_check"
OWN_SERVICES_FLAGS: Final = (
    FLAG_EXPORT_CONDITIONS_CHECK,
    FLAG_REGISTRATION_REVIEW,
    FLAG_BUYER_TAX_ID_MISSING,
)

GLOBAL_PLAN_5_10: Final = (
    "docs/product/GLOBAL_PLAN.md §5.10 (internal plan for the chartered accountant; no official "
    "source read)"
)


class OwnServicesParty(Protocol):
    """A party to EximFlow's own invoice, as the seller rules see it. `tax_id` is a tax id that
    its pack already validated, or None."""

    @property
    def country(self) -> str: ...

    @property
    def subdivision(self) -> str | None: ...

    @property
    def tax_id(self) -> str | None: ...

    @property
    def tax_id_type(self) -> str | None: ...

    # The seller's authority to supply abroad without tax (India: the LUT reference) and the first
    # day it applies; None for a buyer or a seller without one.
    @property
    def zero_rating_reference(self) -> str | None: ...

    @property
    def zero_rating_from(self) -> date | None: ...


class OwnServicesError(ValueError):
    """The seller rules can't decide for these parties (`code`: `seller_incomplete`)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class OwnServicesTaxComponent:
    """One tax line's code and rate (percent, e.g. Decimal("9")); the core computes the amount."""

    code: str
    rate: Decimal

    def __post_init__(self) -> None:
        _code(self.code, "a tax component code")
        if not self.rate.is_finite() or self.rate <= 0:
            raise ValueError("a tax component's rate is a positive percentage")


@dataclass(frozen=True, slots=True, kw_only=True)
class OwnServicesTreatment:
    """What the seller's pack decided for one buyer, and the facts it used."""

    treatment_code: str
    components: tuple[OwnServicesTaxComponent, ...]
    legend: str | None
    buyer_id_required: str | None
    place_of_supply: str  # ISO country, or "<country>-<subdivision>"
    sac_code_candidates: tuple[str, ...]
    flags: tuple[str, ...]
    facts: tuple[Provenance, ...]

    def __post_init__(self) -> None:
        _code(self.treatment_code, "a treatment code")
        _unique((c.code for c in self.components), "tax components")
        _text(self.legend, "a legend")
        _unique(self.flags, "flags")
        if any(f not in OWN_SERVICES_FLAGS for f in self.flags):
            raise ValueError("flags are the own-services flags")
        if not self.facts:
            raise ValueError("a treatment names the facts it used")


@dataclass(frozen=True, slots=True, kw_only=True)
class OwnServicesRules:
    """A seller pack's rules for taxing its own services. `decide(seller, buyer, on)` returns the
    treatment or raises `OwnServicesError`."""

    country: str
    decide: Callable[[OwnServicesParty, OwnServicesParty, date], OwnServicesTreatment]

    def __post_init__(self) -> None:
        if not ISO_COUNTRY.fullmatch(self.country):
            raise ValueError("a seller country is an ISO alpha-2 code")


# Seller packs with own-services rules: pack code -> module that defines `RULES`. Imported lazily
# because those modules import this one.
_SELLER_RULES: Final[dict[str, str]] = {"IN": "app.packs.in_.own_services"}


def own_services_rules(pack_code: str) -> OwnServicesRules | None:
    """The seller pack's own-services rules, or None when that pack states none."""
    module = _SELLER_RULES.get(pack_code)
    if module is None:
        return None
    rules = importlib.import_module(module).RULES
    assert isinstance(rules, OwnServicesRules)
    return rules


# ---------------------------------------------------------------------------------------------
# Destination notes


class NoteApplies(StrEnum):
    ALWAYS = "always"  # whatever the buyer's registration
    BUYER_UNREGISTERED = "buyer_unregistered"  # only when the buyer has no validated tax id


@dataclass(frozen=True, slots=True, kw_only=True)
class DestinationNote(PackFact):
    """A note about the buyer's place for EximFlow's operations team. `pack_code` is the code of
    the buyer's pack (`EU` for every member state), or a country whose note differs from its
    pack's (`XI`)."""

    pack_code: str
    applies: NoteApplies
    flag: str | None  # the ops flag it raises, or None (wording only)
    note: str
    wording: str | None = None  # optional invoice wording, for the invoice ticket

    def __post_init__(self) -> None:
        PackFact.__post_init__(self)
        if not CODE.fullmatch(self.pack_code):
            raise ValueError("a destination note names a pack code")
        if self.flag is not None and self.flag not in OWN_SERVICES_FLAGS:
            raise ValueError("a destination note's flag is an own-services flag")
        _text(self.note, "a destination note")
        _text(self.wording, "a destination note's wording")


_REVERSE_CHARGE_WORDING: Final = "Reverse charge: the customer accounts for VAT"

# TODO(verify): EU and UK buyer reverse charge on B2B digital services from a non-established
# seller, and the reverse-charge invoice wording (seen only in GLOBAL_PLAN §5.10 and ticket #224).
# TODO(verify): Saudi Arabia, the UAE and the Philippines may need registration even for B2B-only
# foreign sellers of digital services (seen only in GLOBAL_PLAN §5.10).
_REVERSE_CHARGE = to_verify(
    GLOBAL_PLAN_5_10,
    what=(
        "Confirm that a business buyer in the EU or the UK accounts for the VAT on EximFlow's "
        "subscription under the reverse charge, that a buyer without a VAT number is treated as a "
        "consumer (EU OSS non-Union scheme; UK registration with no threshold), that services "
        "supplied to Northern Ireland (XI) follow UK VAT rather than the EU rules applied to its "
        "goods, and the invoice wording to print. No official source was read."
    ),
)
_REGISTRATION = to_verify(
    GLOBAL_PLAN_5_10,
    what=(
        "Confirm whether a foreign seller of digital services to businesses only must register "
        "for VAT in Saudi Arabia and the UAE, or for VAT in the Philippines. No official source "
        "was read."
    ),
)

DESTINATION_NOTES: Final = (
    *(
        DestinationNote(
            pack_code=code,
            applies=NoteApplies.BUYER_UNREGISTERED,
            flag=FLAG_REGISTRATION_REVIEW,
            note=(
                "A business buyer self-accounts for the VAT (reverse charge); a buyer without a "
                "VAT number may make EximFlow liable to register."
            ),
            wording=_REVERSE_CHARGE_WORDING,
            provenance=_REVERSE_CHARGE,
        )
        # XI: Northern Ireland's services follow UK VAT (get_pack("XI") is the EU pack for goods).
        for code in ("EU", "GB", "XI")
    ),
    *(
        DestinationNote(
            pack_code=code,
            applies=NoteApplies.ALWAYS,
            flag=FLAG_REGISTRATION_REVIEW,
            note=(
                "A foreign seller of digital services may need to register here even when it "
                "sells only to businesses."
            ),
            provenance=_REGISTRATION,
        )
        for code in ("SA", "AE", "PH")
    ),
)


def destination_notes(country: str, pack_code: str, on: date) -> tuple[DestinationNote, ...]:
    """The notes in force on `on` for a buyer in `country` whose pack has `pack_code`: the
    country's own notes when it has any (XI within the EU pack), else its pack's."""

    def of(code: str) -> tuple[DestinationNote, ...]:
        return tuple(n for n in DESTINATION_NOTES if n.pack_code == code and n.in_force(on))

    return of(country.strip().upper()) or of(pack_code)
