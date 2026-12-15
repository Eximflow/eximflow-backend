"""Landed cost of an import shipment (#103, BM-119): the pure apportioning and the service over a
fake repository (no database). The HTTP path is in tests/integration/import_side."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.access_policy import AccessPolicy, FieldClass, HiddenField, SensitiveResource
from app.core.constants import Role
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.models.customs import CustomsDeclaration, CustomsJobCharge
from app.models.freight import FreightQuote, FreightQuoteLine
from app.models.import_side import CustomsDutyLine
from app.models.shipment import Shipment, ShipmentLine
from app.repositories.shipment_costs import RateRow
from app.services.import_side.landed_cost import (
    COMPONENTS,
    BasisMissingError,
    LineFacts,
    MixedUnitsError,
    apportion,
    compute,
    gross_weight_kg,
    quantities_in_one_unit,
)
from app.services.import_side.landed_cost_service import (
    LandedCostService,
    charge_component,
    extra_cost_sources,
)

D = Decimal
TENANT = uuid.uuid4()
ON = date(2026, 12, 1)
AT = datetime(2026, 12, 1, 9, tzinfo=UTC)


# ---------------------------------------------------------------- pure apportioning


@pytest.mark.parametrize(
    ("total", "figures", "currency"),
    [
        (D("100"), [D(1), D(1), D(1)], "INR"),
        (D("0.05"), [D(1), D(1), D(1), D(1), D(1), D(1), D(1)], "USD"),
        (D("1000"), [D(3), D(3), D(3)], "JPY"),
        (D("10.001"), [D(7), D(11), D(13)], "KWD"),
        (D("75000"), [D("600000"), D("400000")], "INR"),
        (D("0.02"), [D(1), D(1), D(1)], "EUR"),
    ],
)
def test_shares_tie_exactly_to_the_total(
    total: Decimal, figures: list[Decimal], currency: str
) -> None:
    shares = apportion(total, figures, currency)
    assert sum(shares) == total
    assert all(s >= 0 for s in shares)


def test_rounding_remainder_goes_to_the_largest_line() -> None:
    # 100 / 3 = 33.333.. -> 33.33 each half up; the 0.01 left goes to the first of the tied largest
    assert apportion(D("100"), [D(1), D(1), D(1)], "INR") == [D("33.34"), D("33.33"), D("33.33")]
    # the largest figure takes it even when it isn't first
    assert apportion(D("100"), [D(1), D(2), D(1)], "INR") == [D("25.00"), D("50.00"), D("25.00")]
    assert apportion(D("10"), [D(1), D(1), D(4)], "INR") == [D("1.67"), D("1.67"), D("6.66")]
    # half up can overshoot: the largest line gives the cent back
    assert apportion(D("0.02"), [D(1), D(1), D(1)], "INR") == [D("0.00"), D("0.01"), D("0.01")]
    # ... and when the largest line can't give it all back, the next largest lines do
    assert apportion(D("0.05"), [D(1)] * 7, "USD") == [D("0.00")] * 2 + [D("0.01")] * 5


def test_line_a_of_the_ticket_example() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    lines = [
        LineFacts(a, 1, "Resin", D("600000"), D("600000"), D("20000"), "KGM"),
        LineFacts(b, 2, "Pigment", D("400000"), D("400000"), D("10000"), "KGM"),
    ]
    result = compute(
        lines,
        {"duty": D("75000"), "freight": D("50000"), "broker": D("10000")},
        basis="value",
        currency="INR",
    )
    first, second = result.lines
    assert first.amounts["duty"] == D("45000.00")
    assert first.amounts["freight"] == D("30000.00")
    assert first.amounts["broker"] == D("6000.00")
    assert first.landed_total == D("681000.00")
    assert first.landed_unit_cost == D("34.0500")  # per KGM
    assert second.landed_total == D("454000.00")
    assert result.landed_total == first.landed_total + second.landed_total == D("1135000.00")
    for c in COMPONENTS:
        assert first.amounts[c] + second.amounts[c] == result.totals[c]


def test_missing_figures_name_the_lines() -> None:
    lines = [
        LineFacts(uuid.uuid4(), 1, "A", D(1), D(5), D(1), "KGM"),
        LineFacts(uuid.uuid4(), 2, "B", D(1), None, D(1), "KGM"),
        LineFacts(uuid.uuid4(), 3, "C", D(1), None, D(1), "KGM"),
    ]
    with pytest.raises(BasisMissingError) as exc:
        compute(lines, {"duty": D(1)}, basis="weight", currency="INR")
    assert exc.value.line_nos == [2, 3]
    zero = [LineFacts(uuid.uuid4(), 1, "A", D(0), D(0), D(1), "KGM")]
    with pytest.raises(BasisMissingError):
        compute(zero, {"duty": D(1)}, basis="value", currency="INR")


def test_gross_weight_in_kg() -> None:
    assert gross_weight_kg(D("2"), "TNE") == D("2000")
    assert gross_weight_kg(D("500"), "KGM") == D("500")
    assert gross_weight_kg(None, "KGM") is None
    assert gross_weight_kg(D("1"), None) is None
    assert gross_weight_kg(D("1"), "MTR") is None  # a length is no weight


@pytest.mark.parametrize(
    ("description", "component"),
    [
        ("Port charges", "port"),
        ("THC at Nhava Sheva", "port"),
        ("terminal handling", "port"),
        ("Wharfage", "port"),
        ("Agency fee", "broker"),
        ("Documentation", "broker"),
    ],
)
def test_ac4_charges_classify_by_description(description: str, component: str) -> None:
    assert charge_component(description) == component


def test_extension_point_is_empty_in_v1() -> None:
    assert extra_cost_sources() == []


# ---------------------------------------------------------------- the service on a fake repository


@dataclass
class FakeRepo:
    shipment_row: Shipment | None
    line_rows: list[ShipmentLine] = field(default_factory=list)
    declaration: CustomsDeclaration | None = None
    duty_rows: list[CustomsDutyLine] = field(default_factory=list)
    quote: FreightQuote | None = None
    quote_rows: list[FreightQuoteLine] = field(default_factory=list)
    charges: list[CustomsJobCharge] = field(default_factory=list)
    rate_rows: list[RateRow] = field(default_factory=list)
    bank_bills: list[tuple[uuid.UUID, Decimal, str, date]] = field(default_factory=list)
    freight_bills: list[tuple[uuid.UUID, Decimal, str, date]] = field(default_factory=list)
    base: str = "INR"

    async def base_currency(self, tenant_id: uuid.UUID) -> str | None:
        return self.base

    async def shipment(self, shipment_id: uuid.UUID) -> Shipment | None:
        row = self.shipment_row
        return row if row is not None and row.id == shipment_id else None

    async def lines(self, shipment_id: uuid.UUID) -> list[ShipmentLine]:
        return self.line_rows

    async def import_declaration(self, shipment_id: uuid.UUID) -> CustomsDeclaration | None:
        return self.declaration

    async def duty_lines(self, declaration_id: uuid.UUID) -> list[CustomsDutyLine]:
        return self.duty_rows

    async def billed_freight_and_bank(
        self, shipment_id: uuid.UUID
    ) -> tuple[
        list[tuple[uuid.UUID, Decimal, str, date]], list[tuple[uuid.UUID, Decimal, str, date]]
    ]:
        return self.freight_bills, self.bank_bills

    async def chosen_quote(self, shipment_id: uuid.UUID) -> FreightQuote | None:
        return self.quote

    async def quote_lines(self, quote_id: uuid.UUID) -> list[FreightQuoteLine]:
        return self.quote_rows

    async def job_charges(self, shipment_id: uuid.UUID) -> list[CustomsJobCharge]:
        return self.charges

    async def rates(self, currencies: Any, *, start: date, end: date) -> list[RateRow]:
        return [r for r in self.rate_rows if start <= r.rate_date <= end]


def shipment(direction: str = "import", incoterm: str = "FOB") -> Shipment:
    return Shipment(id=uuid.uuid4(), tenant_id=TENANT, trade_direction=direction, incoterm=incoterm)


def line(no: int, value: str | None, currency: str | None = "INR", **kw: Any) -> ShipmentLine:
    values: dict[str, Any] = {
        "quantity": D("10000"),
        "quantity_unit": "KGM",
        "gross_weight": D("10000"),
        "weight_unit": "KGM",
    }
    values.update(kw)
    return ShipmentLine(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        line_no=no,
        description=f"Synthetic line {no}",
        value_amount=D(value) if value is not None else None,
        value_currency=currency,
        **values,
    )


def declaration(**kw: Any) -> CustomsDeclaration:
    values: dict[str, Any] = {
        "currency": "INR",
        "base_currency": "INR",
        "exchange_rate": None,
        "data": {},
        "declaration_date": ON,
    }
    values.update(kw)
    return CustomsDeclaration(id=uuid.uuid4(), tenant_id=TENANT, **values)


def duty(
    code: str, amount: str, recoverable: bool | None, currency: str = "INR"
) -> CustomsDutyLine:
    return CustomsDutyLine(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        levy_code=code,
        amount=D(amount),
        currency=currency,
        recoverable=recoverable,
    )


def quote(
    *lines: tuple[str, str, str, str], containers: int = 2
) -> tuple[FreightQuote, list[FreightQuoteLine]]:
    q = FreightQuote(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        container_count=containers,
        received_at=AT,
        created_at=AT,
        landed_amount=None,
        landed_currency=None,
    )
    rows = [
        FreightQuoteLine(
            id=uuid.uuid4(),
            quote_id=q.id,
            line_no=n,
            charge_code=code,
            side="freight" if code == "OCEAN" else "destination",
            basis=basis,
            unit_amount=D(amount),
            currency=currency,
        )
        for n, (code, basis, amount, currency) in enumerate(lines, start=1)
    ]
    return q, rows


def charge(
    description: str, amount: str, currency: str = "INR", position: int = 1
) -> CustomsJobCharge:
    return CustomsJobCharge(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        position=position,
        description=description,
        currency=currency,
        amount=D(amount),
        created_at=AT,
    )


def service(repo: FakeRepo, policy: AccessPolicy | None = None) -> LandedCostService:
    return LandedCostService(TENANT, repo, policy or AccessPolicy.for_role(Role.FINANCE))  # type: ignore[arg-type]


def cn_in_import() -> FakeRepo:
    """CN -> IN: two lines of 6,00,000 and 4,00,000, duty from #93, a chosen quote, two
    customs job charges and insurance on the bill of entry."""
    q, rows = quote(("OCEAN", "per_container", "20000", "INR"), ("THC", "per_bl", "10000", "INR"))
    return FakeRepo(
        shipment_row=shipment(),
        line_rows=[line(1, "600000"), line(2, "400000")],
        declaration=declaration(data={"insurance": {"amount": "5000", "currency": "INR"}}),
        duty_rows=[
            duty("BCD", "45000", False),
            duty("BCD", "30000", False),
            duty("SWS", "4500", False),
            duty("SWS", "3000", False),
            duty("IGST", "116100", True),
            duty("IGST", "77400", True),
        ],
        quote=q,
        quote_rows=rows,
        charges=[charge("Agency fee", "10000"), charge("Port THC", "5000", position=2)],
    )


async def test_ac1_lines_tie_exactly_and_igst_is_only_recoverable() -> None:
    repo = cn_in_import()
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.currency == "INR"
    assert read.basis == "value"
    t = read.totals
    assert (t.goods_value, t.duty, t.non_recoverable_tax) == (D(1000000), D(82500), D(0))
    assert (t.freight, t.insurance, t.broker, t.port, t.bank, t.other) == (
        D(50000),
        D(5000),
        D(10000),
        D(5000),
        D(0),
        D(0),
    )
    assert t.landed_total == D(1152500)
    # IGST appears only as recoverable tax, never in a cost
    assert read.recoverable_tax == D(193500)
    a, b = read.lines
    assert (a.duty, a.freight, a.broker, a.port, a.insurance) == (
        D(49500),
        D(30000),
        D(6000),
        D(3000),
        D(3000),
    )
    assert a.landed_total == D(691500)
    assert a.landed_unit_cost == D("69.1500")
    assert a.unit == "KGM"
    for key in (
        "goods_value",
        "duty",
        "non_recoverable_tax",
        "freight",
        "insurance",
        "broker",
        "port",
        "bank",
        "other",
        "landed_total",
    ):
        assert getattr(a, key) + getattr(b, key) == getattr(t, key), key
    assert read.missing == ["bank"]
    assert read.unconverted == []
    assert read.flags == []
    kinds = {(s.kind, s.component) for s in read.sources}
    assert ("freight_quote", "freight") in kinds
    assert ("customs_duty_line", "recoverable_tax") in kinds
    assert ("customs_job_charge", "port") in kinds
    assert ("customs_declaration", "insurance") in kinds
    assert ("shipment_line", "goods_value") in kinds
    freight = [s for s in read.sources if s.kind == "freight_quote"]
    assert [(s.id, s.amount) for s in freight] == [(repo.quote.id, D(50000))]  # type: ignore[union-attr]


async def test_a_levy_of_unknown_recovery_is_non_recoverable_tax_with_a_flag() -> None:
    repo = cn_in_import()
    repo.duty_rows.append(duty("AIDC", "1000", None))
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.totals.non_recoverable_tax == D(1000)
    assert read.flags == ["recoverability_unknown"]


async def test_ac2_weight_basis_converts_tonnes() -> None:
    repo = cn_in_import()
    repo.line_rows = [
        line(1, "600000", gross_weight=D("1"), weight_unit="TNE"),
        line(2, "400000", gross_weight=D("3000"), weight_unit="KGM"),
    ]
    read = await service(repo).get(repo.shipment_row.id, "weight")  # type: ignore[union-attr]
    a, b = read.lines
    assert read.basis == "weight"
    assert (a.freight, b.freight) == (D(12500), D(37500))  # 1,000 kg : 3,000 kg
    assert a.goods_value == D(600000)  # goods value stays the line's own
    assert a.landed_total + b.landed_total == read.totals.landed_total


async def test_ac2_missing_weight_lists_the_lines() -> None:
    repo = cn_in_import()
    repo.line_rows = [
        line(1, "600000"),
        line(2, "400000", gross_weight=None, weight_unit=None),
        line(3, "1", gross_weight=None, weight_unit=None),
    ]
    with pytest.raises(UnprocessableError) as exc:
        await service(repo).get(repo.shipment_row.id, "weight")  # type: ignore[union-attr]
    assert exc.value.details == {
        "code": "landed_cost_basis_missing",
        "basis": "weight",
        "line_nos": [2, 3],
    }


async def test_quantity_basis() -> None:
    repo = cn_in_import()
    repo.line_rows = [line(1, "600000", quantity=D(1)), line(2, "400000", quantity=D(3))]
    read = await service(repo).get(repo.shipment_row.id, "quantity")  # type: ignore[union-attr]
    assert [ln.broker for ln in read.lines] == [D(2500), D(7500)]
    assert read.lines[0].landed_unit_cost is not None


async def test_ac3_a_cost_without_a_rate_is_unconverted_and_out_of_the_totals() -> None:
    repo = cn_in_import()
    aed = charge("Delivery order", "700", currency="AED", position=3)
    repo.charges.append(aed)
    repo.rate_rows = [RateRow("USD", "INR", ON, D("83.25"), uuid.uuid4())]
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert [(u.kind, u.id, u.component, u.amount, u.currency) for u in read.unconverted] == [
        ("customs_job_charge", aed.id, "broker", D(700), "AED")
    ]
    assert read.totals.broker == D(10000)
    assert all(s.id != aed.id for s in read.sources)


async def test_a_cost_with_a_rate_converts_on_its_date() -> None:
    repo = cn_in_import()
    repo.charges.append(charge("Broker fee", "100", currency="USD", position=3))
    repo.rate_rows = [RateRow("USD", "INR", ON, D("83.25"), uuid.uuid4())]
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.totals.broker == D("18325.00")
    assert read.unconverted == []


async def test_goods_value_uses_the_declarations_exchange_rate() -> None:
    repo = cn_in_import()
    repo.line_rows = [line(1, "7200", "USD"), line(2, "4800", "USD")]
    repo.declaration = declaration(currency="USD", exchange_rate=D("83.3333"))
    # a recorded rate exists but the declaration's own rate wins for goods
    repo.rate_rows = [RateRow("USD", "INR", ON, D("80"), uuid.uuid4())]
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert [ln.goods_value for ln in read.lines] == [D("599999.76"), D("399999.84")]


async def test_goods_without_any_rate_are_unconverted_and_value_basis_needs_them() -> None:
    repo = cn_in_import()
    repo.line_rows = [line(1, "600000"), line(2, "4800", "CNY")]
    with pytest.raises(UnprocessableError) as exc:
        await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert exc.value.details is not None
    assert exc.value.details["line_nos"] == [2]
    read = await service(repo).get(repo.shipment_row.id, "weight")  # type: ignore[union-attr]
    assert [(u.component, u.currency) for u in read.unconverted] == [("goods_value", "CNY")]
    assert read.totals.goods_value == D(600000)


async def test_ac5_an_export_shipment_is_refused() -> None:
    repo = cn_in_import()
    repo.shipment_row = shipment("export")
    with pytest.raises(ConflictError) as exc:
        await service(repo).get(repo.shipment_row.id)
    assert exc.value.details == {"code": "landed_cost_not_import"}


@pytest.mark.parametrize(
    "rule",
    [
        HiddenField(FieldClass.COST),
        HiddenField(FieldClass.COST, SensitiveResource.FREIGHT),
        HiddenField(FieldClass.COST, SensitiveResource.CUSTOMS_JOB),
        HiddenField(FieldClass.COST, SensitiveResource.VENDOR_BILL),
    ],
)
async def test_ac5_costs_hidden_is_403(rule: HiddenField) -> None:
    repo = cn_in_import()
    policy = AccessPolicy.build(AccessPolicy.for_role(Role.FINANCE).permissions, [rule])
    with pytest.raises(PermissionDeniedError) as exc:
        await service(repo, policy).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert exc.value.details == {"code": "costs_hidden"}


async def test_a_role_without_cost_rights_is_403() -> None:
    repo = cn_in_import()
    with pytest.raises(PermissionDeniedError):
        await service(repo, AccessPolicy.for_role(Role.VIEWER)).get(repo.shipment_row.id)  # type: ignore[union-attr]


async def test_unknown_shipment_is_404() -> None:
    repo = cn_in_import()
    with pytest.raises(NotFoundError):
        await service(repo).get(uuid.uuid4())


async def test_ac6_missing_insurance_bank_freight_and_duty() -> None:
    repo = FakeRepo(shipment_row=shipment(), line_rows=[line(1, "1000")])
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.missing == ["duty", "freight", "insurance", "bank"]
    assert read.totals.landed_total == D(1000)
    repo = cn_in_import()
    repo.declaration = declaration(data={})
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.missing == ["insurance", "bank"]
    assert read.totals.insurance == D(0)


# ---------------------------------------------------------------- fix round (review of #103)


def test_negative_totals_tie_exactly() -> None:
    # a credit is spread as its absolute value, every share negated
    assert apportion(D("-100.01"), [D(1)] * 3, "INR") == [
        D("-33.33"),
        D("-33.34"),
        D("-33.34"),
    ]
    assert apportion(D("-100.00"), [D(1)] * 3, "INR") == [
        D("-33.34"),
        D("-33.33"),
        D("-33.33"),
    ]
    shares = apportion(D("-0.05"), [D(1)] * 7, "USD")
    assert shares == [D("0.00")] * 2 + [D("-0.01")] * 5
    assert sum(shares) == D("-0.05")
    assert all(not s.is_signed() for s in shares if s == 0)  # no "-0.00"


@settings(max_examples=400, deadline=None)
@given(
    total=st.decimals(min_value=D("-1000000"), max_value=D("1000000"), places=4, allow_nan=False),
    figures=st.lists(
        st.decimals(min_value=D(0), max_value=D("100000"), places=3, allow_nan=False),
        min_size=1,
        max_size=12,
    ).filter(lambda fs: sum(fs) > 0),
    currency=st.sampled_from(["INR", "USD", "JPY", "KWD"]),
)
def test_shares_always_tie_and_keep_the_totals_sign(
    total: Decimal, figures: list[Decimal], currency: str
) -> None:
    from app.services.pricing import round_money

    rounded = round_money(total, currency)
    shares = apportion(total, figures, currency)
    assert sum(shares) == rounded
    for share in shares:
        assert share == 0 or (share > 0) == (rounded > 0)


def test_quantities_in_one_unit() -> None:
    same = [(D(2), "C62"), (D(3), "C62")]
    assert quantities_in_one_unit(same) == [D(2), D(3)]
    assert quantities_in_one_unit([(D(1), "TNE"), (D(500), "KGM")]) == [D(1), D("0.5")]
    with pytest.raises(MixedUnitsError) as exc:
        quantities_in_one_unit([(D(1), "KGM"), (D(5), "C62")])
    assert exc.value.units == ["C62", "KGM"]


async def test_quantity_basis_same_unit() -> None:
    repo = cn_in_import()
    repo.line_rows = [
        line(1, "600000", quantity=D(10), quantity_unit="C62"),
        line(2, "400000", quantity=D(30), quantity_unit="C62"),
    ]
    read = await service(repo).get(repo.shipment_row.id, "quantity")  # type: ignore[union-attr]
    assert [ln.broker for ln in read.lines] == [D(2500), D(7500)]


async def test_quantity_basis_converts_units_of_one_dimension() -> None:
    repo = cn_in_import()
    repo.line_rows = [
        line(1, "600000", quantity=D(1), quantity_unit="TNE"),
        line(2, "400000", quantity=D(3000), quantity_unit="KGM"),
    ]
    read = await service(repo).get(repo.shipment_row.id, "quantity")  # type: ignore[union-attr]
    # 1 t : 3,000 kg, not 1 : 3,000
    assert [ln.broker for ln in read.lines] == [D(2500), D(7500)]
    # the unit cost stays per the line's own unit
    assert [ln.unit for ln in read.lines] == ["TNE", "KGM"]


async def test_quantity_basis_refuses_units_that_dont_convert() -> None:
    repo = cn_in_import()
    repo.line_rows = [
        line(1, "600000", quantity=D(10), quantity_unit="C62"),
        line(2, "400000", quantity=D(3000), quantity_unit="KGM"),
    ]
    with pytest.raises(UnprocessableError) as exc:
        await service(repo).get(repo.shipment_row.id, "quantity")  # type: ignore[union-attr]
    assert exc.value.details == {"code": "landed_cost_mixed_units", "units": ["C62", "KGM"]}
    # other bases don't need the quantities to add up
    read = await service(repo).get(repo.shipment_row.id, "value")  # type: ignore[union-attr]
    assert read.totals.landed_total > 0


async def test_sources_carry_the_rate_and_its_date() -> None:
    repo = cn_in_import()
    repo.line_rows = [line(1, "7200", "USD"), line(2, "4800", "USD")]
    repo.declaration = declaration(currency="USD", exchange_rate=D("83.3333"))
    usd = charge("Broker fee", "100", currency="USD", position=3)
    repo.charges.append(usd)
    repo.rate_rows = [RateRow("USD", "INR", date(2026, 11, 28), D("83.25"), uuid.uuid4())]
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    goods = [s for s in read.sources if s.kind == "shipment_line"]
    assert {(s.rate, s.rate_date) for s in goods} == {(D("83.3333"), ON)}
    [fee] = [s for s in read.sources if s.id == usd.id]
    assert (fee.amount, fee.rate, fee.rate_date) == (D("8325.00"), D("83.25"), date(2026, 11, 28))
    inr = next(s for s in read.sources if s.kind == "customs_duty_line")
    assert (inr.rate, inr.rate_date) == (D(1), None)
    dumped = read.model_dump(mode="json")
    assert {"rate": "83.25", "rate_date": "2026-11-28"}.items() <= next(
        s for s in dumped["sources"] if s["id"] == str(usd.id)
    ).items()


@pytest.mark.parametrize(
    ("incoterm", "expected"),
    [
        ("CIF", ["freight_in_goods_value", "insurance_in_goods_value"]),
        ("CIP", ["freight_in_goods_value", "insurance_in_goods_value"]),
        ("CFR", ["freight_in_goods_value"]),
        ("CPT", ["freight_in_goods_value"]),
        ("FOB", []),
        ("EXW", []),
    ],
)
async def test_incoterm_double_counting_is_flagged_not_excluded(
    incoterm: str, expected: list[str]
) -> None:
    repo = cn_in_import()
    repo.shipment_row = shipment(incoterm=incoterm)
    repo.quote_rows = [r for r in repo.quote_rows if r.charge_code == "OCEAN"]
    read = await service(repo).get(repo.shipment_row.id)
    assert read.warnings == expected
    assert read.totals.freight == D(40000)  # still counted
    assert read.totals.insurance == D(5000)


async def test_no_incoterm_warning_without_a_separate_cost() -> None:
    repo = FakeRepo(shipment_row=shipment(incoterm="CIF"), line_rows=[line(1, "1000")])
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.warnings == []


async def test_destination_charges_overlap() -> None:
    repo = cn_in_import()  # the quote has destination THC; the customs job has charges
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.warnings == ["destination_charges_overlap"]
    assert read.totals.port == D(5000)  # nothing excluded
    repo.charges = []
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.warnings == []
    repo = cn_in_import()
    repo.quote_rows = [r for r in repo.quote_rows if r.charge_code == "OCEAN"]
    read = await service(repo).get(repo.shipment_row.id)  # type: ignore[union-attr]
    assert read.warnings == []


async def test_a_value_without_a_currency_is_missing_not_dropped() -> None:
    repo = cn_in_import()
    repo.line_rows = [line(1, "600000"), line(2, "400000", currency=None)]
    read = await service(repo).get(repo.shipment_row.id, "weight")  # type: ignore[union-attr]
    assert "goods_value" in read.missing
    assert read.totals.goods_value == D(600000)


async def test_freight_bills_use_their_own_currency_and_bill_date() -> None:
    repo = cn_in_import()
    assert repo.shipment_row is not None
    earlier = date(2026, 11, 28)
    repo.rate_rows = [
        RateRow("USD", "INR", earlier, D("80"), uuid.uuid4()),
        RateRow("USD", "INR", ON, D("85"), uuid.uuid4()),
    ]
    repo.freight_bills = [
        (uuid.uuid4(), D("100"), "USD", earlier),
        (uuid.uuid4(), D("10"), "USD", ON),
        (uuid.uuid4(), D("150"), "INR", ON),
    ]
    read = await service(repo).get(repo.shipment_row.id)
    assert read.totals.freight == D("9000")
    assert [row.freight for row in read.lines] == [D("5400"), D("3600")]
    assert [row.id for row in read.sources if row.component == "freight"] == [
        bill[0] for bill in repo.freight_bills
    ]


async def test_bank_bill_keeps_freight_quote_and_converts_on_bill_date() -> None:
    repo = cn_in_import()
    assert repo.shipment_row is not None
    earlier = date(2026, 11, 28)
    repo.rate_rows = [
        RateRow("USD", "INR", earlier, D("80"), uuid.uuid4()),
        RateRow("USD", "INR", ON, D("85"), uuid.uuid4()),
    ]
    fee, unknown = uuid.uuid4(), uuid.uuid4()
    repo.bank_bills = [(fee, D("10"), "USD", earlier), (unknown, D("7"), "EUR", earlier)]
    read = await service(repo).get(repo.shipment_row.id)
    assert read.totals.bank == D("800")
    assert [row.bank for row in read.lines] == [D("480"), D("320")]
    assert read.totals.freight == D("50000")
    assert [s.id for s in read.sources if s.component == "bank"] == [fee]
    assert [s.id for s in read.unconverted if s.component == "bank"] == [unknown]
