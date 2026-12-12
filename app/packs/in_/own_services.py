"""India: how EximFlow's own subscription (a service it supplies from India) is taxed (#224,
ADR 0437). Every datum here is to verify until the owner's chartered accountant confirms it.

- A buyer in India pays GST: CGST + SGST/UTGST when the place of supply is in the seller's state,
  IGST otherwise. The place of supply for a registered buyer is its location (IGST Act s.12(2)(a));
  for an unregistered buyer it is its address on record, else the supplier's location
  (s.12(2)(b)). The states are read from the GSTINs' first two digits.
- A buyer outside India: the supply is an export of services when IGST Act s.2(6) holds, a zero
  rated supply (s.16(1)(a)). With a Letter of Undertaking furnished for the current financial year
  (CGST Rules r.96A; Notification 37/2017-Central Tax: "for a financial year") it is made under the
  pack's `EXPORT_LUT` treatment, whose legend is printed verbatim; without one it is the pack's
  `EXPORT_IGST_PAID` treatment, IGST 18% on the invoice. Whether s.2(6) holds (payment in
  convertible foreign exchange, or in Indian rupees where the RBI permits; the supplier and the
  recipient not merely establishments of a distinct person) is for EximFlow's operations team:
  flag `export_conditions_check`.

Sources read for this module on 2026-12-12 are cited in each datum's provenance.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Final

from app.packs._global.own_services import (
    FLAG_BUYER_TAX_ID_MISSING,
    FLAG_EXPORT_CONDITIONS_CHECK,
    OwnServicesError,
    OwnServicesParty,
    OwnServicesRules,
    OwnServicesTaxComponent,
    OwnServicesTreatment,
)
from app.packs.facts import Provenance, TaxTreatment, to_verify
from app.packs.in_.facts import TAX_TREATMENTS
from app.packs.in_.gov_files import ISO_3166_2_TO_GST_STATE
from app.packs.in_.tax_ids import GST_STATE_CODES, validate_gstin

COUNTRY: Final = "IN"
GSTIN: Final = "GSTIN"

# Official pages read for this module, 2026-12-12.
CGST_RATE_11_2017: Final = "https://gstcouncil.gov.in/sites/default/files/2024-05/download_4.pdf"  # Notification 11/2017-Central Tax (Rate), as issued 28.06.2017
CGST_RATE_11_2017_ANNEXURE: Final = "https://gstcouncil.gov.in/sites/default/files/2024-05/notification11-cgst-annexure.pdf"  # its Annexure: Scheme of Classification of Services
IGST_RATE_8_2017: Final = "https://gstcouncil.gov.in/sites/default/files/2024-02/8-rate_notification-igst-01.04.2019.pdf"  # Notification 8/2017-Integrated Tax (Rate), as amended up to 01.04.2019
CGST_RULE_96A: Final = "https://taxinformation.cbic.gov.in/content/html/tax_repository/gst/rules/cgst_rules/active/chapter10/rule96a_v1.00.html"
LUT_NOTIFICATION_37_2017: Final = "https://www.gstcouncil.gov.in/sites/default/files/2024-04/notfctn-37-central-tax-english.pdf"  # Notification 37/2017-Central Tax: LUT conditions and safeguards
_IGST_ACT: Final = (
    "https://taxinformation.cbic.gov.in/content/html/tax_repository/gst/acts/2017_IGST_Act/active"
)
IGST_ACT_S2: Final = f"{_IGST_ACT}/chapteri/section2_v1.00.html"
IGST_ACT_S7: Final = f"{_IGST_ACT}/chapteriv/section7_v1.00.html"
IGST_ACT_S8: Final = f"{_IGST_ACT}/chapteriv/section8_v1.00.html"
IGST_ACT_S12: Final = f"{_IGST_ACT}/chapterv/section12_v1.00.html"
IGST_ACT_S13: Final = f"{_IGST_ACT}/chapterv/section13_v1.00.html"
IGST_ACT_S16: Final = f"{_IGST_ACT}/chaptervii/section16_v1.00.html"
READ: Final = "(read 2026-12-12)"


def _src(url: str, note: str = "") -> str:
    return f"{url} {READ}{note}"


# --- Data (every datum to verify) -------------------------------------------------------------

# TODO(verify): GST rate on EximFlow's subscription: 18% (CGST 9% + SGST/UTGST 9%, or IGST 18%).
RATE_PROVENANCE: Final = to_verify(
    _src(CGST_RATE_11_2017, ": entry 21(ii), Heading 9983, central tax 9 per cent"),
    _src(
        IGST_RATE_8_2017,
        ": entry 21(ii), Heading 9983, integrated tax 18 per cent; an updated version that states "
        "it 'has no legal binding or force'",
    ),
    what=(
        "Confirm the rate for EximFlow's subscription: CGST 9% + SGST/UTGST 9% intra-state, IGST "
        "18% inter-state. Read: Notification 11/2017-Central Tax (Rate) as issued on 28.06.2017 "
        "(entry 21(ii) Heading 9983 'Other professional, technical and business services', and "
        "17(ii) Heading 9973 IP right in IT software, both 9%) and the 01.04.2019 consolidated "
        "copy of 8/2017-Integrated Tax (Rate) (18%), a convenience copy that says it 'has no legal "
        "binding or force'. Not read: the Gazette text, later amendments of either (including the "
        "2025 rate amendments), and the State/UT tax rate notifications (SGST/UTGST 9% assumed "
        "equal to CGST)."
    ),
)
CGST: Final = OwnServicesTaxComponent("CGST", Decimal("9"))
SGST: Final = OwnServicesTaxComponent("SGST", Decimal("9"))
IGST: Final = OwnServicesTaxComponent("IGST", Decimal("18"))

# TODO(verify): the SAC code of EximFlow's subscription (candidates 998314, 998315, 997331).
SAC_PROVENANCE: Final = to_verify(
    _src(CGST_RATE_11_2017_ANNEXURE),
    what=(
        "The chartered accountant picks the SAC code: 998314 (information technology design and "
        "development services), 998315 (hosting and information technology infrastructure "
        "provisioning services) or 997331 (licensing services for the right to use computer "
        "software and databases), as named in the Annexure to 11/2017-Central Tax (Rate)."
    ),
)
SAC_CODE_CANDIDATES: Final = ("998314", "998315", "997331")

# TODO(verify): place of supply in India: registered buyer's location, else address on record.
DOMESTIC_POS_PROVENANCE: Final = to_verify(
    _src(IGST_ACT_S12),
    _src(IGST_ACT_S7),
    _src(IGST_ACT_S8),
    what=(
        "Confirm that s.12(2) applies to the subscription (none of s.12(3)-(14)): place of supply "
        "is a registered buyer's location (s.12(2)(a)), else the address on record, else the "
        "supplier's location (s.12(2)(b)); intra-State when the supplier's location and the place "
        "of supply are in the same State/UT (s.8(2)), else inter-State (s.7(3)). The State is read "
        "from the GSTIN's first two digits (GSTN state code; no official GSTIN format read), or "
        "from the buyer's ISO 3166-2 subdivision."
    ),
)

# TODO(verify): export of services: IGST Act s.2(6) conditions and place of supply s.13(2).
EXPORT_PROVENANCE: Final = to_verify(
    _src(IGST_ACT_S2),
    _src(IGST_ACT_S13),
    _src(IGST_ACT_S16),
    what=(
        "Confirm that the subscription to a buyer outside India is an export of services: "
        "s.13(2) puts the place of supply at the recipient's location (or s.13(12) for online "
        "information and database access services, also the recipient's location); s.2(6) "
        "needs the supplier in India, the recipient and place of supply outside India, payment "
        "in convertible foreign exchange (or INR where the RBI permits) and not merely "
        "establishments of a distinct person; s.16(1)(a) makes it a zero rated supply, made under "
        "LUT only while a current-year LUT is held (IN-OWN-LUT-VALIDITY)."
    ),
)

# TODO(verify): tax per line rounded to 2 decimal places (the currency's minor unit), half up.
ROUNDING_PROVENANCE: Final = to_verify(
    _src(CGST_RATE_11_2017),
    what=(
        "Confirm the rounding of GST on the invoice: each tax line to the currency's minor unit "
        "(paise for INR), half up. Neither notification read states a rounding rule."
    ),
)


# TODO(verify): an LUT covers one financial year (1 April - 31 March); none current means IGST paid.
LUT_VALIDITY_PROVENANCE: Final = to_verify(
    _src(LUT_NOTIFICATION_37_2017, ": condition (ii), the LUT is furnished 'for a financial year'"),
    _src(CGST_RULE_96A, ": r.96A(1), an LUT in FORM GST RFD-11 furnished prior to export"),
    what=(
        "Confirm that an LUT covers only the financial year (1 April to 31 March) it is furnished "
        "for, that its first day is the date from which EximFlow's settings say it applies, and "
        "that without a current LUT the export of services is invoiced on payment of IGST at 18% "
        "(refund claimed later). The April-March year was not read on an official page."
    ),
)


def _treatment(code: str) -> TaxTreatment:
    return next(t for t in TAX_TREATMENTS if t.code == code)


def export_lut() -> TaxTreatment:
    """The pack's zero rated export treatment under LUT (verified; `facts.py`)."""
    return _treatment("EXPORT_LUT")


def export_igst_paid() -> TaxTreatment:
    """The pack's export treatment on payment of IGST (verified; `facts.py`)."""
    return _treatment("EXPORT_IGST_PAID")


def financial_year_start(day: date) -> date:
    """1 April of the financial year `day` falls in."""
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


def lut_current(reference: str | None, valid_from: date | None, on: date) -> bool:
    """An LUT reference is held and covers `on`: it applies from `valid_from` in the same
    financial year as `on`."""
    if not (reference and reference.strip()) or valid_from is None:
        return False
    return valid_from <= on and financial_year_start(valid_from) == financial_year_start(on)


# Every datum this module adds, for the verify register test.
DATA: Final[dict[str, Provenance]] = {
    "rate": RATE_PROVENANCE,
    "sac": SAC_PROVENANCE,
    "domestic_place_of_supply": DOMESTIC_POS_PROVENANCE,
    "export_of_services": EXPORT_PROVENANCE,
    "rounding": ROUNDING_PROVENANCE,
    "lut_validity": LUT_VALIDITY_PROVENANCE,
}


# --- Decision -------------------------------------------------------------------------------


def _gstin_state(tax_id: str | None, tax_id_type: str | None) -> str | None:
    if not tax_id or (tax_id_type is not None and tax_id_type.upper() != GSTIN):
        return None
    result = validate_gstin(tax_id)
    return result.value[:2] if result.ok and result.value is not None else None


def _subdivision_state(subdivision: str | None) -> str | None:
    """'IN-27' (GST state code) or 'IN-MH' (ISO 3166-2) -> '27'."""
    if not subdivision:
        return None
    raw = subdivision.strip().upper()
    code = raw.removeprefix(f"{COUNTRY}-")
    if code.isdigit() and code.zfill(2) in GST_STATE_CODES:
        return code.zfill(2)
    mapped = ISO_3166_2_TO_GST_STATE.get(f"{COUNTRY}-{code}")
    return mapped.zfill(2) if mapped else None


def decide(seller: OwnServicesParty, buyer: OwnServicesParty, on: date) -> OwnServicesTreatment:
    seller_state = _gstin_state(seller.tax_id, seller.tax_id_type)
    if seller.country.upper() != COUNTRY or seller_state is None:
        raise OwnServicesError(
            "seller_incomplete", "the seller needs a valid GSTIN to decide its own invoice's tax"
        )
    if buyer.country.upper() != COUNTRY:
        under_lut = lut_current(seller.zero_rating_reference, seller.zero_rating_from, on)
        export = export_lut() if under_lut else export_igst_paid()
        if not export.in_force(on):
            raise OwnServicesError("rules_missing", "no export treatment in force on that date")
        flags = [FLAG_EXPORT_CONDITIONS_CHECK]
        if not (buyer.tax_id and buyer.tax_id.strip()):
            flags.append(FLAG_BUYER_TAX_ID_MISSING)
        facts = (export.provenance, EXPORT_PROVENANCE, LUT_VALIDITY_PROVENANCE, SAC_PROVENANCE)
        return OwnServicesTreatment(
            treatment_code=export.code,
            components=() if under_lut else (IGST,),
            legend=export.legend,
            buyer_id_required=None,
            place_of_supply=buyer.country.upper(),
            sac_code_candidates=SAC_CODE_CANDIDATES,
            flags=tuple(flags),
            facts=facts if under_lut else (*facts, RATE_PROVENANCE, ROUNDING_PROVENANCE),
        )
    buyer_state = _gstin_state(buyer.tax_id, buyer.tax_id_type)
    registered = buyer_state is not None
    if buyer_state is None:
        # s.12(2)(b): the address on record, else the supplier's location.
        buyer_state = _subdivision_state(buyer.subdivision) or seller_state
    intra = buyer_state == seller_state
    return OwnServicesTreatment(
        treatment_code="IN_DOMESTIC_INTRA" if intra else "IN_DOMESTIC_INTER",
        components=(CGST, SGST) if intra else (IGST,),
        legend=None,
        buyer_id_required=GSTIN if registered else None,
        place_of_supply=f"{COUNTRY}-{buyer_state}",
        sac_code_candidates=SAC_CODE_CANDIDATES,
        flags=() if registered else (FLAG_BUYER_TAX_ID_MISSING,),
        facts=(RATE_PROVENANCE, DOMESTIC_POS_PROVENANCE, SAC_PROVENANCE, ROUNDING_PROVENANCE),
    )


RULES: Final = OwnServicesRules(country=COUNTRY, decide=decide)
