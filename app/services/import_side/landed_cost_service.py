"""Landed cost of an import shipment, apportioned per line (#103, BM-119, SHP-23). Read only.

Gathers the costs of the shipment from their records, converts each to the workspace's base
currency once, and spreads the shipment-level costs over the lines (`landed_cost.compute`):

- goods value: each shipment line's value; converted with the import declaration's exchange rate
  when the declaration is in the line's currency and the workspace's, else the recorded rate;
- duty, non-recoverable and recoverable tax: the duty lines of the shipment's latest import
  declaration that isn't cancelled (#93). `recoverable` True is recoverable tax (shown apart, not
  a cost); False is duty; None is non-recoverable tax with the flag `recoverability_unknown`;
- freight: approved freight allocations, otherwise the chosen quote (ADR 0283 §6);
- insurance: the declaration's `data.insurance` (else zero, `missing: insurance`);
- broker and port: the customs job's charges, by description (port, terminal, THC, wharf: port);
- bank: direct bank charge allocations on counted service bills, at the bill date.

Every other amount is converted with the newest recorded rate within 30 days of its date
(`fx_convert`); an amount without a rate is listed in `unconverted` and left out of the totals.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Final

from app.core import clock, copy
from app.core.access_policy import AccessPolicy, FieldClass, SensitiveResource, field_visible
from app.core.constants import TradeDirection
from app.core.copy.landed_cost import LANDED_COST
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.sales_constants import FX_MAX_AGE_DAYS
from app.core.tracking_constants import ChargeBasis, ChargeCode, ChargeSide
from app.models.customs import CustomsDeclaration
from app.models.shipment import ShipmentLine
from app.repositories.landed_cost import LandedCostRepository
from app.repositories.shipment_costs import RateRow
from app.schemas.import_side import (
    LandedCostAmounts,
    LandedCostComponent,
    LandedCostFlag,
    LandedCostLine,
    LandedCostMissing,
    LandedCostRead,
    LandedCostSource,
    LandedCostSourceKind,
    LandedCostUnconverted,
    LandedCostWarning,
)
from app.services.freight.landed_cost import ChargeInput, landed_cost
from app.services.fx_convert import Converted, Converter
from app.services.import_side.landed_cost import (
    COMPONENTS,
    Basis,
    BasisMissingError,
    Component,
    LineFacts,
    MixedUnitsError,
    compute,
    gross_weight_kg,
    quantities_in_one_unit,
)
from app.services.payments.matching import FxRate
from app.services.pricing import round_money

ZERO = Decimal(0)
PORT_CHARGE = re.compile(r"port|terminal|thc|wharf", re.IGNORECASE)
# Incoterms (2020 and the older ones still quoted) whose seller price includes the main carriage,
# and those whose seller insures it or carries the risk to the destination.
FREIGHT_INCLUDED: Final = frozenset(
    {"CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP", "DAT", "DDU", "DEQ", "DES", "CNF"}
)
INSURANCE_INCLUDED: Final = frozenset(
    {"CIF", "CIP", "DAP", "DPU", "DDP", "DAT", "DDU", "DEQ", "DES"}
)
# Freight quote lines at destination that a customs broker or port also charges.
DESTINATION_CODES: Final = frozenset(
    {ChargeCode.THC.value, ChargeCode.DO.value, ChargeCode.CUSTOMS.value}
)
BASIS_LABELS: Final[dict[Basis, str]] = {
    "value": "value",
    "weight": "gross weight",
    "quantity": "quantity",
}


@dataclass(frozen=True)
class CostItem:
    """One amount from a record, in its own currency, dated for the exchange rate."""

    component: LandedCostComponent
    kind: LandedCostSourceKind
    id: uuid.UUID
    amount: Decimal
    currency: str
    on: date


def extra_cost_sources() -> list[CostItem]:
    """Extension point for other costs beyond direct allocations.
    None in v1."""
    return []


def charge_component(description: str) -> Component:
    """A customs job charge is a port cost when its description says so; else the broker's."""
    return "port" if PORT_CHARGE.search(description) else "broker"


class LandedCostService:
    def __init__(
        self, tenant_id: uuid.UUID, repo: LandedCostRepository, policy: AccessPolicy
    ) -> None:
        self._tenant_id = tenant_id
        self._repo = repo
        self._policy = policy

    async def get(self, shipment_id: uuid.UUID, basis: Basis = "value") -> LandedCostRead:
        shipment = await self._repo.shipment(shipment_id)
        if shipment is None:
            raise NotFoundError(copy.SHIPMENT["not_found"])
        if not self.costs_visible():
            raise PermissionDeniedError(
                LANDED_COST["costs_hidden"], details={"code": "costs_hidden"}
            )
        if shipment.trade_direction != TradeDirection.IMPORT.value:
            raise ConflictError(
                LANDED_COST["not_import"], details={"code": "landed_cost_not_import"}
            )
        base = await self._repo.base_currency(self._tenant_id)
        assert base is not None
        today = clock.now().date()

        lines = await self._repo.lines(shipment.id)
        declaration = await self._repo.import_declaration(shipment.id)
        missing: list[LandedCostMissing] = []
        flags: list[LandedCostFlag] = []
        items: list[CostItem] = []

        on_declaration = (declaration.declaration_date if declaration else None) or today
        goods_items = [
            CostItem(
                "goods_value",
                "shipment_line",
                ln.id,
                ln.value_amount,
                ln.value_currency,
                on_declaration,
            )
            for ln in lines
            if ln.value_amount is not None and ln.value_currency is not None
        ]
        # A value without its currency can't be counted: listed as missing, never dropped quietly.
        if any(ln.value_amount is None or ln.value_currency is None for ln in lines):
            missing.append("goods_value")

        if declaration is None:
            missing.append("duty")
        else:
            for row in await self._repo.duty_lines(declaration.id):
                component: LandedCostComponent
                if row.recoverable is True:
                    component = "recoverable_tax"
                elif row.recoverable is False:
                    component = "duty"
                else:
                    component = "non_recoverable_tax"
                    if "recoverability_unknown" not in flags:
                        flags.append("recoverability_unknown")
                items.append(
                    CostItem(
                        component,
                        "customs_duty_line",
                        row.id,
                        row.amount,
                        row.currency,
                        on_declaration,
                    )
                )

        freight, bank = await self._repo.billed_freight_and_bank(shipment.id)
        quote = None if freight else await self._repo.chosen_quote(shipment.id)
        destination_lines = False
        if freight:
            for bill_id, amount, currency, bill_date in freight:
                items.append(
                    CostItem("freight", "vendor_bill", bill_id, amount, currency, bill_date)
                )
        elif quote is None:
            missing.append("freight")
        else:
            on_quote = (quote.received_at or quote.created_at).date()
            quote_lines = await self._repo.quote_lines(quote.id)
            destination_lines = any(
                ln.side == ChargeSide.DESTINATION.value and ln.charge_code in DESTINATION_CODES
                for ln in quote_lines
            )
            totals: dict[str, Decimal] = {}
            if quote_lines:
                priced = landed_cost(
                    [
                        ChargeInput(
                            code=ChargeCode(ln.charge_code),
                            side=ChargeSide(ln.side),
                            basis=ChargeBasis(ln.basis),
                            unit_amount=ln.unit_amount,
                            currency=ln.currency,
                        )
                        for ln in quote_lines
                    ],
                    quote.container_count,
                )
                totals = priced.totals
            elif quote.landed_amount is not None and quote.landed_currency is not None:
                totals = {quote.landed_currency: quote.landed_amount}
            for currency, amount in sorted(totals.items()):
                items.append(
                    CostItem("freight", "freight_quote", quote.id, amount, currency, on_quote)
                )

        insurance = _insurance(declaration, on_declaration)
        if insurance is None:
            missing.append("insurance")
        else:
            items.append(insurance)

        charges = await self._repo.job_charges(shipment.id)
        for charge in charges:
            items.append(
                CostItem(
                    charge_component(charge.description),
                    "customs_job_charge",
                    charge.id,
                    charge.amount,
                    charge.currency,
                    charge.created_at.date(),
                )
            )

        extra = extra_cost_sources()
        for bill_id, amount, currency, bill_date in bank:
            items.append(CostItem("bank", "vendor_bill", bill_id, amount, currency, bill_date))
        if not bank and not any(i.component == "bank" for i in extra):
            missing.append("bank")
        items.extend(extra)

        warnings = _warnings(shipment.incoterm, items, destination_lines and bool(charges))

        everything = goods_items + items
        currencies = {base, *(i.currency for i in everything)}
        dates = [i.on for i in everything] + [today]
        rates = await self._repo.rates(
            currencies, start=min(dates) - timedelta(days=FX_MAX_AGE_DAYS), end=max(dates)
        )
        converters = _Converters(rates, base)

        sources: list[LandedCostSource] = []
        unconverted: list[LandedCostUnconverted] = []

        def unconvertible(item: CostItem) -> None:
            unconverted.append(
                LandedCostUnconverted(
                    kind=item.kind,
                    id=item.id,
                    component=item.component,
                    amount=item.amount,
                    currency=item.currency,
                )
            )

        goods: dict[uuid.UUID, Decimal] = {}
        for item in goods_items:
            value = _goods_in_base(item, declaration, base, converters)
            if value is None:
                unconvertible(item)
                continue
            goods[item.id] = value.amount
            sources.append(_source(item, value))

        costs: dict[LandedCostComponent, Decimal] = {}
        for item in items:
            found = converters.at(item.on).convert(item.amount, item.currency)
            if found is None:
                unconvertible(item)
                continue
            costs[item.component] = costs.get(item.component, ZERO) + found.amount
            sources.append(_source(item, found))

        try:
            quantities = quantities_in_one_unit([(ln.quantity, ln.quantity_unit) for ln in lines])
        except MixedUnitsError as exc:
            if basis == "quantity":
                raise UnprocessableError(
                    LANDED_COST["mixed_units"].format(units=", ".join(exc.units)),
                    details={"code": "landed_cost_mixed_units", "units": exc.units},
                ) from exc
            quantities = [None for _ in lines]
        facts = [
            _facts(ln, basis, goods.get(ln.id), quantity)
            for ln, quantity in zip(lines, quantities, strict=True)
        ]
        try:
            result = compute(
                facts,
                {c: costs.get(c, ZERO) for c in COMPONENTS},
                basis=basis,
                currency=base,
            )
        except BasisMissingError as exc:
            numbers = ", ".join(str(n) for n in exc.line_nos)
            raise UnprocessableError(
                LANDED_COST["basis_missing"].format(basis=BASIS_LABELS[basis], lines=numbers),
                details={
                    "code": "landed_cost_basis_missing",
                    "basis": basis,
                    "line_nos": exc.line_nos,
                },
            ) from exc

        return LandedCostRead(
            shipment_id=shipment.id,
            currency=base,
            basis=basis,
            lines=[
                LandedCostLine(
                    line_id=lc.facts.line_id,
                    description=lc.facts.description,
                    goods_value=lc.facts.goods_value,
                    **lc.amounts,
                    landed_total=lc.landed_total,
                    landed_unit_cost=lc.landed_unit_cost,
                    unit=lc.facts.unit,
                )
                for lc in result.lines
            ],
            totals=LandedCostAmounts(
                goods_value=result.goods_value,
                **result.totals,
                landed_total=result.landed_total,
            ),
            recoverable_tax=costs.get("recoverable_tax", ZERO),
            sources=sources,
            missing=missing,
            unconverted=unconverted,
            flags=flags,
            warnings=warnings,
        )

    def costs_visible(self) -> bool:
        """The total can reveal any underlying source's costs (ADR 0145)."""
        return all(
            field_visible(self._policy, FieldClass.COST, resource)
            for resource in (
                SensitiveResource.FREIGHT,
                SensitiveResource.CUSTOMS_JOB,
                SensitiveResource.VENDOR_BILL,
            )
        )


def _insurance(declaration: CustomsDeclaration | None, on: date) -> CostItem | None:
    if declaration is None:
        return None
    raw = (declaration.data or {}).get("insurance")
    if not isinstance(raw, dict):
        return None
    currency = raw.get("currency")
    try:
        amount = Decimal(str(raw.get("amount")).strip())
    except (InvalidOperation, ValueError):
        return None
    if not isinstance(currency, str) or not amount.is_finite() or amount < 0:
        return None
    return CostItem(
        "insurance", "customs_declaration", declaration.id, amount, currency.upper(), on
    )


def _goods_in_base(
    item: CostItem,
    declaration: CustomsDeclaration | None,
    base: str,
    converters: _Converters,
) -> Converted | None:
    """A line's value in the base currency: the declaration's exchange rate (dated the
    declaration's day) when it converts this currency to the workspace's, else the recorded rate;
    None without either."""
    if (
        item.currency != base
        and declaration is not None
        and declaration.exchange_rate is not None
        and declaration.currency == item.currency
        and declaration.base_currency == base
    ):
        return Converted(
            round_money(item.amount * declaration.exchange_rate, base),
            declaration.exchange_rate,
            declaration.declaration_date,
        )
    return converters.at(item.on).convert(item.amount, item.currency)


def _source(item: CostItem, converted: Converted) -> LandedCostSource:
    """A source with the amount in base currency and the rate that converted it (1 and no date
    for an amount already in base currency)."""
    return LandedCostSource(
        kind=item.kind,
        id=item.id,
        amount=converted.amount,
        component=item.component,
        rate=converted.rate,
        rate_date=converted.rate_date,
    )


def _warnings(
    incoterm: str | None, items: Sequence[CostItem], destination_overlap: bool
) -> list[LandedCostWarning]:
    """Possible double counting, flagged and never excluded: the incoterm puts freight or
    insurance in the supplier's price while a separate freight or insurance cost is counted too;
    or the freight quote carries destination charges (THC, DO, customs) while the customs job has
    port or broker charges as well."""
    term = (incoterm or "").strip().upper()
    out: list[LandedCostWarning] = []
    if term in FREIGHT_INCLUDED and any(i.component == "freight" for i in items):
        out.append("freight_in_goods_value")
    if term in INSURANCE_INCLUDED and any(i.component == "insurance" for i in items):
        out.append("insurance_in_goods_value")
    if destination_overlap:
        out.append("destination_charges_overlap")
    return out


def _facts(
    line: ShipmentLine, basis: Basis, goods: Decimal | None, quantity: Decimal | None
) -> LineFacts:
    figure: Decimal | None
    if basis == "value":
        figure = goods
    elif basis == "weight":
        figure = gross_weight_kg(line.gross_weight, line.weight_unit)
    else:
        figure = quantity
    return LineFacts(
        line_id=line.id,
        line_no=line.line_no,
        description=line.description,
        goods_value=goods if goods is not None else ZERO,
        figure=figure,
        quantity=line.quantity,
        unit=line.quantity_unit,
    )


class _Converters:
    """One `Converter` per date, over the rates fetched once."""

    def __init__(self, rates: Sequence[RateRow], base: str) -> None:
        self._rates = [FxRate(r.base, r.quote, r.rate_date, r.rate, r.id) for r in rates]
        self._base = base
        self._by_date: dict[date, Converter] = {}

    def at(self, on: date) -> Converter:
        found = self._by_date.get(on)
        if found is None:
            found = self._by_date[on] = Converter(self._rates, self._base, on)
        return found
