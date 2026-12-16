"""Dedupe (tax id, email domain, fuzzy name) and turning mapped rows into create-schemas."""

from __future__ import annotations

import uuid

import pytest

from app.core.constants import PartyRole, ProductCategory
from app.core.integration_constants import ImportField
from app.services.imports.dedupe import (
    PartyKey,
    ProductKey,
    business_domain,
    find_party_duplicate,
    find_product_duplicate,
    name_similarity,
    normalize_name,
    party_key,
)
from app.services.imports.values import (
    build_party,
    build_product,
    classify_tax_id,
    effective_values,
    mapped_values,
    parse_bool,
    parse_country,
    parse_currency,
    parse_int,
    parse_number,
    parse_phone,
    parse_roles,
    parse_unit,
)

F = ImportField

EXISTING = [
    party_key(
        id=uuid.uuid4(),
        legal_name="Rhein Chemie Synthetic GmbH",
        country="DE",
        tax_values=["DE 123 456 789"],
        domains=["rhein-chemie.example"],
    ),
    party_key(
        id=uuid.uuid4(),
        legal_name="Global Trading LLC",
        country="AE",
        tax_values=[],
        domains=["gmail.com"],
    ),
]


def candidate(
    name: str,
    country: str = "DE",
    tax: list[str] | None = None,
    domains: list[str | None] | None = None,
) -> PartyKey:
    return party_key(
        id=None, legal_name=name, country=country, tax_values=tax or [], domains=domains or []
    )


def test_same_tax_id_despite_formatting() -> None:
    dup = find_party_duplicate(candidate("Totally Different", tax=["de123456789"]), EXISTING)
    assert dup is not None
    assert dup.reason == "tax_id"


def test_same_business_email_domain() -> None:
    dup = find_party_duplicate(candidate("Other", domains=["sales@Rhein-Chemie.example"]), EXISTING)
    assert dup is not None
    assert dup.reason == "email_domain"


def test_free_mail_domain_never_matches() -> None:
    assert (
        find_party_duplicate(candidate("New Co", country="AE", domains=["x@gmail.com"]), EXISTING)
        is None
    )


@pytest.mark.parametrize(
    "name",
    [
        "Rhein-Chemie Synthetic GmbH",
        "RHEIN CHEMIE SYNTHETIC",
        "Rhein Chemie Synthetic G.m.b.H.",
        "Rhein Chemie Synthetc GmbH",
    ],
)
def test_fuzzy_name_matches_in_the_same_country(name: str) -> None:
    dup = find_party_duplicate(candidate(name), EXISTING)
    assert dup is not None
    assert dup.reason == "name"


def test_same_name_in_another_country_is_not_a_duplicate() -> None:
    assert find_party_duplicate(candidate("Global Trading LLC", country="IN"), EXISTING) is None


def test_different_company_is_not_a_duplicate() -> None:
    assert find_party_duplicate(candidate("Rhein Logistics GmbH"), EXISTING) is None


def test_name_helpers() -> None:
    assert normalize_name("The Acme & Sons Pvt. Ltd.") == "acme sons"
    assert name_similarity("Acme Ltd", "ACME Limited") == 1.0
    assert name_similarity("", "x") == 0.0
    assert business_domain("www.acme.example") == "acme.example"
    assert business_domain(None) is None
    assert business_domain("nodot") is None


def test_product_duplicates() -> None:
    existing = [ProductKey(uuid.uuid4(), "CUM-01", "Cumin seeds 99%", "090931")]
    assert find_product_duplicate(ProductKey(None, "cum-01", "x", None), existing) is not None
    same = find_product_duplicate(ProductKey(None, "NEW", "Cumin Seeds 99%", "09093100"), existing)
    assert same is not None
    assert same[1] == "product"
    assert same[0].label == "CUM-01"
    assert (
        find_product_duplicate(ProductKey(None, "NEW", "Cumin seeds 99%", "091030"), existing)
        is None
    )


# ---------------------------------------------------------------- values


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("Germany", "DE"),
        ("germany", "DE"),
        ("DE", "DE"),
        ("deu", "DE"),
        ("UAE", "AE"),
        ("USA", "US"),
        ("Atlantis", None),
    ],
)
def test_parse_country(value: str, code: str | None) -> None:
    assert parse_country(value) == code


def test_small_parsers() -> None:
    assert parse_currency("eur") == "EUR"
    assert parse_currency("EURO") is None
    assert parse_int("30 days") == 30
    assert parse_int("none") is None
    assert parse_unit("kgs") == "KGM"
    assert parse_unit("KGM") == "KGM"
    assert parse_unit("bushels") is None
    assert parse_bool("Yes") is True
    assert parse_bool("nahi") is False
    assert parse_bool("maybe") is None
    assert parse_phone("98200 12345", "IN") == "+919820012345"
    assert parse_phone("12", "IN") is None


@pytest.mark.parametrize(
    ("value", "roles"),
    [
        ("Customer", [PartyRole.CUSTOMER]),
        ("Buyer / Consignee", [PartyRole.CUSTOMER, PartyRole.CONSIGNEE]),
        ("Suppliers", [PartyRole.SUPPLIER]),
        ("CHA", [PartyRole.CUSTOMS_BROKER]),
        ("freight forwarder", [PartyRole.FREIGHT_FORWARDER]),
        ("shipping_line", [PartyRole.SHIPPING_LINE]),
        ("alien", []),
    ],
)
def test_parse_roles(value: str, roles: list[PartyRole]) -> None:
    assert parse_roles(value) == roles


def test_tax_id_type_comes_from_the_country_pack() -> None:
    assert classify_tax_id("IN", "27AAPFU0939F1ZV") == ("GSTIN", "27AAPFU0939F1ZV", True)
    assert classify_tax_id("IN", "garbage-1")[0] == "TAX"


PARTY_MAP = {
    0: F.LEGAL_NAME,
    1: F.COUNTRY,
    2: F.EMAIL,
    3: F.PHONE,
    4: F.CONTACT_NAME,
    5: F.ADDRESS_LINE1,
    6: F.CITY,
    7: F.ROLES,
    8: F.PAYMENT_TERMS_DAYS,
    9: F.TAX_ID,
    10: F.DEFAULT_CURRENCY,
    11: F.IGNORE,
}


def test_build_party_with_contact_and_address() -> None:
    row = build_party(
        PARTY_MAP,
        (
            "Acme Synthetic",
            "India",
            "Ravi@Acme.example",
            "98200 12345",
            "Ravi",
            "Plot 7",
            "Pune",
            "Supplier",
            "45 days",
            "27AAPFU0939F1ZV",
            "inr",
            "x",
        ),
    )
    assert row.errors == []
    assert row.party is not None
    assert row.party.country == "IN"
    assert row.party.roles == [PartyRole.SUPPLIER]
    assert row.party.email_domains == ["acme.example"]
    assert row.party.payment_terms_days == 45
    assert row.party.default_currency == "INR"
    assert row.party.tax_ids[0].type == "GSTIN"
    assert row.contact is not None
    assert row.contact.phone == "+919820012345"
    assert row.contact.email == "ravi@acme.example"
    assert row.address is not None
    assert row.address.city == "Pune"


@pytest.mark.parametrize(
    ("cells", "field", "code", "message"),
    [
        ((None, "IN"), F.LEGAL_NAME, "required", "Company name is empty."),
        (("Acme", None), F.COUNTRY, "required", "Country is empty."),
        (
            ("Acme", "Atlantis"),
            F.COUNTRY,
            "country_unknown",
            "We don't recognise the country 'Atlantis'. Use its name or 2-letter code.",
        ),
        (
            ("Acme", "IN", "not-an-email"),
            F.EMAIL,
            "contact.email_invalid",
            "This is not a valid email address.",
        ),
        (
            ("Acme", "IN", None, "12"),
            F.PHONE,
            "contact.phone_invalid",
            "This is not a valid phone number.",
        ),
        (
            ("Acme", "IN", None, None, None, None, None, "Distributer"),
            F.ROLES,
            "role_unknown",
            "We don't recognise the party type 'Distributer'. Use customer, supplier, "
            "forwarder, CHA, bank, carrier or insurer.",
        ),
        (
            ("Acme", "IN", None, None, None, None, None, None, "thirty"),
            F.PAYMENT_TERMS_DAYS,
            "not_a_number",
            None,
        ),
        (
            ("Acme", "IN", None, None, None, None, None, None, "400"),
            F.PAYMENT_TERMS_DAYS,
            "out_of_range",
            "Credit days must be between 0 and 365.",
        ),
        (
            ("Acme", "IN", None, None, None, None, None, None, None, None, "ZZQ"),
            F.DEFAULT_CURRENCY,
            "currency.unknown",
            "ZZQ is not an ISO currency code.",
        ),
        (
            ("A" * 301, "IN"),
            F.LEGAL_NAME,
            "too_long",
            "Company name is longer than 300 characters.",
        ),
    ],
)
def test_build_party_errors(
    cells: tuple[str | None, ...], field: F, code: str, message: str | None
) -> None:
    row = build_party(PARTY_MAP, cells)
    assert row.party is None
    found = [e for e in row.errors if e.field is field and e.code == code]
    assert found, row.errors
    if message is not None:
        assert found[0].message == message


def test_build_party_defaults_role_to_other() -> None:
    row = build_party({0: F.LEGAL_NAME, 1: F.COUNTRY}, ("Acme", "DE"))
    assert row.party is not None
    assert row.party.roles == [PartyRole.OTHER]
    assert row.contact is None


PRODUCT_MAP = {
    0: F.SKU,
    1: F.NAME,
    2: F.UNIT,
    3: F.HS_CODE,
    4: F.CATEGORY,
    5: F.IS_DG,
    6: F.ORIGIN_COUNTRY,
    7: F.NET_WEIGHT_PER_UNIT,
    8: F.DESCRIPTION,
    9: F.DEFAULT_PACKING,
}


def test_build_product() -> None:
    row = build_product(
        PRODUCT_MAP,
        (
            "CUM 01",
            "Cumin seeds",
            "kg",
            "0909.31",
            "spices",
            "no",
            "India",
            "25,5 kg",
            "Bold",
            "25 kg bags",
        ),
    )
    assert row.errors == []
    assert row.product is not None
    assert row.product.sku == "CUM-01"
    assert row.product.unit == "KGM"
    assert row.product.hs_code == "090931"
    assert row.product.category is ProductCategory.FOOD
    assert row.product.is_dg is False
    assert str(row.product.net_weight_per_unit) == "25.5"


@pytest.mark.parametrize(
    ("cells", "field", "code", "message"),
    [
        ((None, "x"), F.SKU, "required", "SKU is empty."),
        (("S1", None), F.NAME, "required", "Product name is empty."),
        (
            ("S1", "x", "bushels"),
            F.UNIT,
            "unit_unknown",
            "We don't recognise the unit 'bushels'. Use kg, pcs, MT, litre or a UN/ECE code.",
        ),
        (
            ("S1", "x", "kg", None, None, "maybe"),
            F.IS_DG,
            "not_yes_no",
            "Dangerous goods must be yes or no, not 'maybe'.",
        ),
        (
            ("S1", "x", "kg", None, None, None, "Atlantis"),
            F.ORIGIN_COUNTRY,
            "country_unknown",
            None,
        ),
        # A code that lost its leading zero in a spreadsheet ("0909.31" -> 90931).
        (("S1", "x", "kg", "90931"), F.HS_CODE, "hs.length", None),
        (("S1", "x", "kg", "HS-ABCD"), F.HS_CODE, "hs.format", None),
        (("S1", "x", "kg", "0000"), F.HS_CODE, "hs.chapter", None),
        (
            ("S1", "x", "kg", None, None, None, None, "heavy"),
            F.NET_WEIGHT_PER_UNIT,
            "not_a_number",
            "Net weight must be a number, not 'heavy'.",
        ),
        (("S" * 65, "x"), F.SKU, "too_long", "SKU is longer than 64 characters."),
    ],
)
def test_build_product_errors(
    cells: tuple[str | None, ...], field: F, code: str, message: str | None
) -> None:
    row = build_product(PRODUCT_MAP, cells)
    assert row.product is None
    found = [e for e in row.errors if e.field is field and e.code == code]
    assert found, row.errors
    if message is not None:
        assert found[0].message == message


# ---------------------------------------------------------------- a row's values (ADR 0106)


def test_effective_values_apply_a_persons_fixes_over_the_cells() -> None:
    mapping = {0: F.LEGAL_NAME, 1: F.COUNTRY, 2: F.IGNORE, 3: F.EMAIL}
    cells = (" Acme ", "Atlantis", "x", None)
    assert mapped_values(mapping, cells) == {F.LEGAL_NAME: "Acme", F.COUNTRY: "Atlantis"}
    fixed = effective_values(
        mapping, cells, {"country": " DE ", "email": "a@acme.example", "legal_name": ""}
    )
    assert fixed == {F.COUNTRY: "DE", F.EMAIL: "a@acme.example"}


def test_effective_values_cut_long_fixes() -> None:
    fixed = effective_values({}, (), {"notes": "x" * 5000})
    assert len(fixed[F.NOTES]) == 2000


@pytest.mark.parametrize(
    ("raw", "number"),
    [
        ("25", "25"),
        ("25,5 kg", "25.5"),
        ("1,250.5", "1250.5"),
        ("0.75 kgs", "0.75"),
        ("heavy", None),
        ("1.2.3", None),
    ],
)
def test_parse_number(raw: str, number: str | None) -> None:
    assert parse_number(raw) == number


def test_row_error_json_shape() -> None:
    error = build_party(PARTY_MAP, (None, "IN")).errors[0]
    assert error.as_json() == {
        "field": "legal_name",
        "code": "required",
        "message": "Company name is empty.",
    }


def test_product_weight_defaults_to_kg_and_checks_its_unit() -> None:
    row = build_product({0: F.SKU, 1: F.NAME, 2: F.NET_WEIGHT_PER_UNIT}, ("S1", "x", "2,5"))
    assert row.product is not None
    assert (str(row.product.net_weight_per_unit), row.product.weight_unit) == ("2.5", "KGM")
    bad = build_product(
        {0: F.SKU, 1: F.NAME, 2: F.NET_WEIGHT_PER_UNIT, 3: F.WEIGHT_UNIT},
        ("S1", "x", "2", "stone"),
    )
    assert [(e.field, e.code) for e in bad.errors] == [(F.WEIGHT_UNIT, "unit_unknown")]


def test_a_zero_weight_is_refused_by_the_product_schema() -> None:
    row = build_product({0: F.SKU, 1: F.NAME, 2: F.NET_WEIGHT_PER_UNIT}, ("S1", "x", "0"))
    assert row.product is None
    assert row.errors[0].field is F.NET_WEIGHT_PER_UNIT
    assert row.errors[0].code == "invalid"
    assert row.errors[0].message.startswith("Net weight isn't valid: ")


def test_a_contact_without_email_or_phone_is_flagged_plainly() -> None:
    row = build_party(PARTY_MAP, ("Acme", "IN", None, None, "Ravi"))
    assert [(e.field, e.code, e.message) for e in row.errors] == [
        (F.EMAIL, "contact_unreachable", "Add an email, phone or WhatsApp number for this contact.")
    ]


@pytest.mark.parametrize("domains", [[], ["rhein-chemie.example"]])
def test_distinct_tax_ids_outweigh_name_and_domain(domains: list[str]) -> None:
    new = candidate("Rhein Chemie Synthetic GmbH", tax=["DE987654321"], domains=domains)
    assert find_party_duplicate(new, EXISTING) is None
