"""Tax on EximFlow's own subscription invoices (#224, ADR 0437). Pure: no DB, no I/O.

`decide_billing_tax` asks the seller's pack for its own-services rules (`get_pack(seller.country)`
then `own_services_rules`), lets them decide the treatment for this buyer, computes each tax line
exactly (`Decimal`, rounded per line to the currency's minor unit, half up), and adds the flags the
buyer's place raises for EximFlow's operations team. Nothing here knows a country: no rules means
no tax invoice (409 `billing_tax_rules_missing`), never a default rate.

Every fact is to verify until the owner's chartered accountant confirms it; the decision says so
in `verified` (all facts used verified) and lists their sources.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from app.core.config import Settings
from app.core.constants import AppEnv
from app.core.copy.billing_tax import BILLING_TAX
from app.core.exceptions import BadRequestError, ConflictError
from app.core.rules_constants import FactStatus
from app.packs._global.own_services import (
    FLAG_BUYER_TAX_ID_MISSING,
    OWN_SERVICES_FLAGS,
    NoteApplies,
    OwnServicesError,
    destination_notes,
    own_services_rules,
)
from app.packs.registry import get_pack
from app.validators.iso import minor_units

# The default `BILLING_SELLER_LEGAL_NAME`: a neutral placeholder production refuses.
SELLER_NAME_PLACEHOLDER: Final = "[Company legal name] Private Limited"
ZERO: Final = Decimal("0")
HUNDRED: Final = Decimal("100")


@dataclass(frozen=True)
class BillingParty:
    country: str
    subdivision: str | None
    tax_id: str | None  # validated by its pack, else None
    tax_id_type: str | None
    legal_name: str
    # Seller only: its authority to supply abroad without tax (India: the LUT reference) and the
    # first day it applies. Optional, so the five contract fields above are unchanged.
    zero_rating_reference: str | None = None
    zero_rating_from: date | None = None


@dataclass(frozen=True)
class TaxLine:
    code: str  # "CGST" | "SGST" | "IGST"
    rate: Decimal  # percent, e.g. Decimal("9")
    amount: Decimal


@dataclass(frozen=True)
class BillingTaxDecision:
    treatment_code: str  # "IN_DOMESTIC_INTRA" | "IN_DOMESTIC_INTER" | "EXPORT_LUT"
    lines: tuple[TaxLine, ...]  # () when zero-rated
    total_tax: Decimal
    legend: str | None  # EXPORT_LUT's legend verbatim when zero-rated
    buyer_id_required: str | None  # "GSTIN" for domestic B2B
    place_of_supply: str  # ISO country or "IN-<state code>"
    sac_code_candidates: tuple[str, ...]
    flags: tuple[
        str, ...
    ]  # "registration_review", "buyer_tax_id_missing", "export_conditions_check"
    verified: bool
    sources: tuple[str, ...]


def _conflict(code: str, **values: str) -> ConflictError:
    return ConflictError(
        BILLING_TAX[code].format(**values), details={"code": f"billing_{code}", **values}
    )


def decide_billing_tax(
    *, seller: BillingParty, buyer: BillingParty, net: Decimal, currency: str, on: date
) -> BillingTaxDecision:
    """How EximFlow's own invoice to `buyer` is taxed on `on`. Raises 409
    `billing_tax_rules_missing` when the seller's pack states no own-services rules, and 409
    `billing_seller_incomplete` when the seller has no valid tax id for them."""
    code = currency.strip().upper()
    digits = minor_units(code) if code == currency else None
    if digits is None:
        raise BadRequestError(
            BILLING_TAX["unknown_currency"].format(currency=currency),
            details={"code": "billing_unknown_currency", "currency": currency},
        )
    exponent = net.as_tuple().exponent
    if not net.is_finite() or net < ZERO or (isinstance(exponent, int) and exponent < -digits):
        raise BadRequestError(
            BILLING_TAX["net_invalid"].format(currency=code, digits=digits),
            details={"code": "billing_net_invalid"},
        )

    seller_pack = get_pack(seller.country)
    rules = own_services_rules(seller_pack.code)
    if rules is None:
        raise _conflict("tax_rules_missing", country=seller.country)
    try:
        treatment = rules.decide(seller, buyer, on)
    except OwnServicesError as exc:
        if exc.code == "seller_incomplete":
            raise _conflict("seller_incomplete", missing="tax id") from exc
        raise _conflict("tax_rules_missing", country=seller.country) from exc

    quantum = Decimal(1).scaleb(-digits)
    lines = tuple(
        TaxLine(
            code=c.code,
            rate=c.rate,
            amount=(net * c.rate / HUNDRED).quantize(quantum, rounding=ROUND_HALF_UP),
        )
        for c in treatment.components
    )

    flags = set(treatment.flags)
    facts = list(treatment.facts)
    if buyer.country.strip().upper() != seller.country.strip().upper():
        registered = bool(buyer.tax_id and buyer.tax_id.strip())
        if not registered:
            flags.add(FLAG_BUYER_TAX_ID_MISSING)
        for note in destination_notes(buyer.country, get_pack(buyer.country).code, on):
            if note.applies is NoteApplies.BUYER_UNREGISTERED and registered:
                continue
            if note.flag is not None:
                flags.add(note.flag)
            facts.append(note.provenance)

    sources = tuple(dict.fromkeys(s for p in facts for s in p.sources))
    return BillingTaxDecision(
        treatment_code=treatment.treatment_code,
        lines=lines,
        total_tax=sum((line.amount for line in lines), ZERO).quantize(quantum),
        legend=treatment.legend,
        buyer_id_required=treatment.buyer_id_required,
        place_of_supply=treatment.place_of_supply,
        sac_code_candidates=treatment.sac_code_candidates,
        flags=tuple(f for f in OWN_SERVICES_FLAGS if f in flags),
        verified=all(p.status is FactStatus.VERIFIED for p in facts),
        sources=sources,
    )


def seller_party(settings: Settings) -> BillingParty:
    """EximFlow's selling entity from the settings (`BILLING_SELLER_*`)."""
    gstin = settings.billing_seller_gstin.strip()
    return BillingParty(
        country=settings.billing_seller_country.strip().upper(),
        subdivision=None,
        tax_id=gstin or None,
        tax_id_type=None,  # the seller pack reads the id itself
        legal_name=settings.billing_seller_legal_name.strip(),
        zero_rating_reference=settings.billing_seller_lut_reference.strip() or None,
        zero_rating_from=settings.billing_seller_lut_valid_from,
    )


def assert_seller_complete(settings: Settings) -> None:
    """In production, refuse to issue a tax invoice while the seller's legal name is the
    placeholder or its GSTIN or LUT reference is empty (409 `billing_seller_incomplete`)."""
    if settings.app_env is not AppEnv.PRODUCTION:
        return
    missing = [
        what
        for what, bad in (
            (
                "legal name",
                settings.billing_seller_legal_name.strip() in ("", SELLER_NAME_PLACEHOLDER),
            ),
            ("GSTIN", not settings.billing_seller_gstin.strip()),
            ("LUT reference", not settings.billing_seller_lut_reference.strip()),
        )
        if bad
    ]
    if missing:
        raise _conflict("seller_incomplete", missing=", ".join(missing))
