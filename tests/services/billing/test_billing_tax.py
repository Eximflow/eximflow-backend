"""#224: tax on EximFlow's own subscription invoices (pure decision, ADR 0437)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.config import Settings
from app.core.exceptions import BadRequestError, ConflictError
from app.packs.in_.facts import IGST_LEGEND, LUT_LEGEND
from app.packs.in_.tax_ids import validate_gstin
from app.services.billing.tax import (
    SELLER_NAME_PLACEHOLDER,
    BillingParty,
    assert_seller_complete,
    decide_billing_tax,
    seller_party,
)

ON = date(2026, 12, 12)
_ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin(state: str) -> str:
    """A synthetic GSTIN with a valid check character."""
    body = f"{state}AAACA1234A1Z"
    return next(body + c for c in _ALNUM if validate_gstin(body + c).ok)


LUT_REF = "AD2704260000001"
SELLER = BillingParty(
    "IN",
    None,
    gstin("27"),
    "GSTIN",
    "Seller Private Limited",
    zero_rating_reference=LUT_REF,
    zero_rating_from=date(2026, 4, 1),  # FY 2026-27, current on ON
)


def buyer(country: str, tax_id: str | None = None, subdivision: str | None = None) -> BillingParty:
    return BillingParty(country, subdivision, tax_id, "VAT" if tax_id else None, "Buyer Ltd")


def test_ac1_domestic_intra_state() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=BillingParty("IN", None, gstin("27"), "GSTIN", "Buyer"),
        net=Decimal("499.00"),
        currency="INR",
        on=ON,
    )
    assert d.treatment_code == "IN_DOMESTIC_INTRA"
    assert [(x.code, x.rate, x.amount) for x in d.lines] == [
        ("CGST", Decimal("9"), Decimal("44.91")),
        ("SGST", Decimal("9"), Decimal("44.91")),
    ]
    assert d.total_tax == Decimal("89.82")
    assert d.buyer_id_required == "GSTIN"
    assert d.place_of_supply == "IN-27"
    assert d.legend is None
    assert d.flags == ()
    assert d.sac_code_candidates == ("998314", "998315", "997331")


def test_ac2_domestic_inter_state() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=BillingParty("IN", None, gstin("29"), "GSTIN", "Buyer"),
        net=Decimal("41999.00"),
        currency="INR",
        on=ON,
    )
    assert d.treatment_code == "IN_DOMESTIC_INTER"
    assert [(x.code, x.rate, x.amount) for x in d.lines] == [
        ("IGST", Decimal("18"), Decimal("7559.82"))
    ]
    assert d.total_tax == Decimal("7559.82")
    assert d.place_of_supply == "IN-29"
    assert d.buyer_id_required == "GSTIN"


def test_domestic_buyer_without_gstin_is_taxed_at_its_address() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=BillingParty("IN", "IN-KA", None, None, "Buyer"),
        net=Decimal("100.00"),
        currency="INR",
        on=ON,
    )
    assert d.treatment_code == "IN_DOMESTIC_INTER"
    assert d.place_of_supply == "IN-29"
    assert d.total_tax == Decimal("18.00")
    assert d.buyer_id_required is None
    assert d.flags == ("buyer_tax_id_missing",)


def test_domestic_buyer_without_gstin_or_address_uses_the_seller_state() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=BillingParty("IN", None, "NOT-A-GSTIN", "GSTIN", "Buyer"),
        net=Decimal("100.00"),
        currency="INR",
        on=ON,
    )
    assert d.treatment_code == "IN_DOMESTIC_INTRA"
    assert d.place_of_supply == "IN-27"
    assert d.flags == ("buyer_tax_id_missing",)


def test_ac3_export_lut_zero_rated() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=buyer("DE", "DE123456789"),
        net=Decimal("499.00"),
        currency="USD",
        on=ON,
    )
    assert d.treatment_code == "EXPORT_LUT"
    assert d.lines == ()
    assert d.total_tax == Decimal("0")
    assert d.legend == LUT_LEGEND
    assert d.place_of_supply == "DE"
    assert d.flags == ("export_conditions_check",)
    assert d.buyer_id_required is None


@pytest.mark.parametrize("country", ["SA", "AE", "PH"])
def test_ac4_registration_review_flags(country: str) -> None:
    b = buyer(country, "300000000000003")
    d = decide_billing_tax(seller=SELLER, buyer=b, net=Decimal("499.00"), currency="USD", on=ON)
    assert d.treatment_code == "EXPORT_LUT"
    assert d.flags == ("export_conditions_check", "registration_review")


def test_ac4_registration_review_not_raised_elsewhere() -> None:
    d = decide_billing_tax(
        seller=SELLER, buyer=buyer("US", "12-3456789"), net=Decimal("10"), currency="USD", on=ON
    )
    assert "registration_review" not in d.flags


@pytest.mark.parametrize(
    ("country", "flags"),
    [
        ("AE", ("export_conditions_check", "registration_review", "buyer_tax_id_missing")),
        ("US", ("export_conditions_check", "buyer_tax_id_missing")),
        # EU/GB: a buyer without a VAT number may make EximFlow liable to register there.
        ("DE", ("export_conditions_check", "registration_review", "buyer_tax_id_missing")),
        ("GB", ("export_conditions_check", "registration_review", "buyer_tax_id_missing")),
    ],
)
def test_ac4_foreign_buyer_without_tax_id(country: str, flags: tuple[str, ...]) -> None:
    d = decide_billing_tax(
        seller=SELLER, buyer=buyer(country), net=Decimal("499.00"), currency="USD", on=ON
    )
    assert d.treatment_code == "EXPORT_LUT"
    assert d.flags == flags


@pytest.mark.parametrize(
    "b",
    [
        BillingParty("IN", None, gstin("27"), "GSTIN", "B"),
        BillingParty("IN", None, gstin("29"), "GSTIN", "B"),
        buyer("DE", "DE123456789"),
        buyer("AE"),
    ],
)
def test_ac5_unverified_and_sourced(b: BillingParty) -> None:
    d = decide_billing_tax(seller=SELLER, buyer=b, net=Decimal("499.00"), currency="INR", on=ON)
    assert d.verified is False
    assert d.sources
    assert len(set(d.sources)) == len(d.sources)
    official = [s for s in d.sources if s.startswith("https://")]
    assert official
    assert all(s.startswith(("https://", "docs/product/GLOBAL_PLAN.md")) for s in d.sources)
    if d.treatment_code == "EXPORT_LUT":
        assert any("section2_v1.00.html" in s for s in d.sources)  # IGST Act s.2(6)
    else:
        assert any("section12_v1.00.html" in s for s in d.sources)  # IGST Act s.12


@pytest.mark.parametrize("country", ["US", "DE", "ZZ", ""])
def test_ac6_no_rules_no_default(country: str) -> None:
    seller = BillingParty(country, None, "X1", "VAT", "Seller")
    with pytest.raises(ConflictError) as err:
        decide_billing_tax(
            seller=seller, buyer=buyer("IN"), net=Decimal("10"), currency="USD", on=ON
        )
    assert err.value.details == {"code": "billing_tax_rules_missing", "country": country}
    assert err.value.http_status == 409


@pytest.mark.parametrize("tax_id", [None, "", "27AAACA1234A1Z0", "29-not-valid"])
def test_seller_without_valid_gstin_is_incomplete(tax_id: str | None) -> None:
    seller = BillingParty("IN", None, tax_id, "GSTIN", "Seller")
    with pytest.raises(ConflictError) as err:
        decide_billing_tax(
            seller=seller, buyer=buyer("DE"), net=Decimal("10"), currency="USD", on=ON
        )
    assert err.value.details is not None
    assert err.value.details["code"] == "billing_seller_incomplete"


@pytest.mark.parametrize(
    ("kwargs", "missing"),
    [
        ({}, "legal name, GSTIN, LUT reference"),
        (
            {"billing_seller_legal_name": "Seller Private Limited", "billing_seller_gstin": "G"},
            "LUT reference",
        ),
        (
            {"billing_seller_gstin": "G", "billing_seller_lut_reference": "AD2701250000001"},
            "legal name",
        ),
        (
            {
                "billing_seller_legal_name": "Seller Private Limited",
                "billing_seller_lut_reference": "AD2701250000001",
                "billing_seller_gstin": "  ",
            },
            "GSTIN",
        ),
    ],
)
def test_ac7_seller_incomplete_in_production(kwargs: dict[str, str], missing: str) -> None:
    settings = Settings(app_env="production", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ConflictError) as err:
        assert_seller_complete(settings)
    assert err.value.details == {"code": "billing_seller_incomplete", "missing": missing}


def test_ac7_seller_complete_or_not_production() -> None:
    complete = {
        "billing_seller_legal_name": "Seller Private Limited",
        "billing_seller_gstin": SELLER.tax_id or "",
        "billing_seller_lut_reference": "AD2701250000001",
        "billing_seller_lut_valid_from": "2026-04-01",
    }
    assert_seller_complete(Settings(app_env="production", **complete))  # type: ignore[arg-type]
    assert_seller_complete(Settings(app_env="development"))
    assert Settings(app_env="test").billing_seller_legal_name == SELLER_NAME_PLACEHOLDER
    party = seller_party(Settings(app_env="test", **complete))  # type: ignore[arg-type]
    assert (party.country, party.tax_id, party.legal_name) == (
        "IN",
        SELLER.tax_id,
        "Seller Private Limited",
    )
    assert (party.zero_rating_reference, party.zero_rating_from) == (
        "AD2701250000001",
        date(2026, 4, 1),
    )
    assert seller_party(Settings(app_env="test")).zero_rating_reference is None


def _seller(reference: str | None, valid_from: date | None) -> BillingParty:
    return BillingParty(
        "IN", None, SELLER.tax_id, "GSTIN", "Seller", zero_rating_reference=reference,
        zero_rating_from=valid_from,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("reference", "valid_from"),
    [
        (None, None),  # no LUT
        (LUT_REF, None),  # reference without the day it applies from
        ("  ", date(2026, 4, 1)),  # blank reference
        (LUT_REF, date(2025, 4, 1)),  # an LUT for an earlier financial year (2025-26)
        (LUT_REF, date(2026, 3, 31)),  # last day of FY 2025-26
        (LUT_REF, date(2026, 12, 13)),  # applies only from after the invoice date
    ],
)
def test_export_without_current_lut_pays_igst(
    reference: str | None, valid_from: date | None
) -> None:
    d = decide_billing_tax(
        seller=_seller(reference, valid_from), buyer=buyer("DE", "DE123456789"),
        net=Decimal("499.00"), currency="USD", on=ON,
    )  # fmt: skip
    assert d.treatment_code == "EXPORT_IGST_PAID"
    assert [(x.code, x.rate, x.amount) for x in d.lines] == [
        ("IGST", Decimal("18"), Decimal("89.82"))
    ]
    assert d.total_tax == Decimal("89.82")
    assert d.legend == IGST_LEGEND
    assert d.place_of_supply == "DE"
    assert d.flags == ("export_conditions_check",)
    assert d.verified is False
    assert any("notfctn-37-central-tax" in s for s in d.sources)


@pytest.mark.parametrize(
    ("valid_from", "on"),
    [
        (date(2026, 4, 1), date(2026, 4, 1)),
        (date(2026, 4, 1), date(2027, 3, 31)),
        (date(2026, 6, 15), date(2026, 12, 12)),
    ],
)
def test_export_with_current_fy_lut_is_zero_rated(valid_from: date, on: date) -> None:
    d = decide_billing_tax(
        seller=_seller(LUT_REF, valid_from), buyer=buyer("DE", "DE123456789"),
        net=Decimal("499.00"), currency="USD", on=on,
    )  # fmt: skip
    assert d.treatment_code == "EXPORT_LUT"
    assert d.lines == ()
    assert d.legend == LUT_LEGEND


def test_lut_lapses_at_the_financial_year_end() -> None:
    seller = _seller(LUT_REF, date(2026, 4, 1))
    on = date(2027, 4, 1)
    d = decide_billing_tax(
        seller=seller, buyer=buyer("AE"), net=Decimal("10"), currency="USD", on=on
    )
    assert d.treatment_code == "EXPORT_IGST_PAID"
    assert d.flags == ("export_conditions_check", "registration_review", "buyer_tax_id_missing")


def test_northern_ireland_gets_the_uk_note() -> None:
    with_vat = decide_billing_tax(
        seller=SELLER, buyer=buyer("XI", "XI123456789"), net=Decimal("10"), currency="GBP", on=ON
    )
    assert with_vat.flags == ("export_conditions_check",)
    without = decide_billing_tax(
        seller=SELLER, buyer=buyer("XI"), net=Decimal("10"), currency="GBP", on=ON
    )
    assert without.flags == (
        "export_conditions_check",
        "registration_review",
        "buyer_tax_id_missing",
    )
    assert any("GLOBAL_PLAN" in s for s in without.sources)


@pytest.mark.parametrize(
    ("net", "currency", "code"),
    [
        ("-1", "INR", "billing_net_invalid"),
        ("499.005", "INR", "billing_net_invalid"),
        ("100.5", "JPY", "billing_net_invalid"),
        ("NaN", "INR", "billing_net_invalid"),
        ("10", "QQQ", "billing_unknown_currency"),
    ],
)
def test_invalid_amount_or_currency(net: str, currency: str, code: str) -> None:
    with pytest.raises(BadRequestError) as err:
        decide_billing_tax(
            seller=SELLER, buyer=buyer("DE"), net=Decimal(net), currency=currency, on=ON
        )
    assert err.value.details is not None
    assert err.value.details["code"] == code


def test_zero_minor_unit_currency_rounds_to_whole_units() -> None:
    d = decide_billing_tax(
        seller=SELLER,
        buyer=BillingParty("IN", None, gstin("29"), "GSTIN", "B"),
        net=Decimal("1003"),
        currency="JPY",
        on=ON,
    )
    assert d.lines[0].amount == Decimal("181")
    assert d.total_tax == Decimal("181")


_NETS = st.decimals(min_value=0, max_value=Decimal("99999999999999"), places=2)
_BUYERS = st.sampled_from(
    [
        BillingParty("IN", None, gstin("27"), "GSTIN", "B"),
        BillingParty("IN", None, gstin("29"), "GSTIN", "B"),
        BillingParty("IN", "IN-MH", None, None, "B"),
        buyer("DE", "DE123456789"),
        buyer("AE"),
    ]
)


@given(net=_NETS, b=_BUYERS)
def test_property_lines_sum_to_total_and_never_negative(net: Decimal, b: BillingParty) -> None:
    d = decide_billing_tax(seller=SELLER, buyer=b, net=net, currency="INR", on=ON)
    assert sum((x.amount for x in d.lines), Decimal("0")) == d.total_tax
    assert d.total_tax >= 0
    assert all(x.amount >= 0 and x.amount == x.amount.quantize(Decimal("0.01")) for x in d.lines)
    assert d.verified is False
