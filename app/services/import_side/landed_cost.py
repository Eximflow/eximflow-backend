"""Landed cost per line of an import shipment (#103, BM-119): pure apportioning, Decimal only.

Each shipment-level cost component (duty, non-recoverable tax, freight, insurance, broker, port,
bank, other) is spread over the lines in proportion to the basis figure (value, gross weight in
kg, or quantity). Each line's share is rounded half up to the currency's minor unit; the rounding
remainder (the component total minus the sum of the rounded shares, positive or negative) goes to
the line with the largest basis figure (ties: the lowest line number), so every component, and so
the landed total, ties exactly to the shipment total. Only when that would make the largest line's
share negative (a tiny total over many lines, where half-up rounding overshoots) is the excess taken
back one minor unit at a time from the lines in order of size. A negative total (a credit) is
spread as its absolute value and every share negated. Goods value is per line already.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Final, Literal

from app.services.pricing import round_money
from app.validators.iso import minor_units
from app.validators.units import convert

ZERO = Decimal(0)
UNIT_COST_PLACES = Decimal("0.0001")
_PRECISION = 60

Basis = Literal["value", "weight", "quantity"]
Component = Literal[
    "duty", "non_recoverable_tax", "freight", "insurance", "broker", "port", "bank", "other"
]
COMPONENTS: Final[tuple[Component, ...]] = (
    "duty",
    "non_recoverable_tax",
    "freight",
    "insurance",
    "broker",
    "port",
    "bank",
    "other",
)


class BasisMissingError(ValueError):
    """Lines without the basis figure the costs are spread by."""

    def __init__(self, basis: Basis, line_nos: Sequence[int]) -> None:
        super().__init__(f"{basis} missing on lines {list(line_nos)}")
        self.basis = basis
        self.line_nos = list(line_nos)


@dataclass(frozen=True)
class LineFacts:
    line_id: uuid.UUID
    line_no: int
    description: str
    goods_value: Decimal
    # The figure costs are spread by (base-currency value, kg, quantity); None when missing.
    figure: Decimal | None
    quantity: Decimal | None
    unit: str | None


@dataclass(frozen=True)
class LineCost:
    facts: LineFacts
    amounts: dict[Component, Decimal]
    landed_total: Decimal
    landed_unit_cost: Decimal | None


@dataclass(frozen=True)
class LandedCostResult:
    lines: tuple[LineCost, ...]
    goods_value: Decimal
    totals: dict[Component, Decimal]
    landed_total: Decimal


def gross_weight_kg(weight: Decimal | None, unit: str | None) -> Decimal | None:
    """A line's gross weight in kilograms (Rec 20 units: KGM, TNE, LBR ...); None when it has
    none or its unit isn't a mass."""
    if weight is None or unit is None:
        return None
    try:
        return convert(weight, unit, "KGM")
    except ValueError:
        return None


class MixedUnitsError(ValueError):
    """Line quantities in units that don't convert to one another (pieces and kilograms)."""

    def __init__(self, units: Sequence[str]) -> None:
        super().__init__(f"quantities in units that don't convert: {list(units)}")
        self.units = list(units)


def quantities_in_one_unit(
    quantities: Sequence[tuple[Decimal | None, str | None]],
) -> list[Decimal | None]:
    """Line quantities as figures of one unit, so a quantity basis never adds kilograms to
    tonnes as they stand: unchanged when every line uses the same unit, else each converted to the
    first line's unit through the units table (Rec 20, same dimension). Units that don't convert
    raise `MixedUnitsError` with the units, sorted."""
    units = {u for q, u in quantities if q is not None and u is not None}
    if len(units) <= 1:
        return [q for q, _ in quantities]
    target = next(u for q, u in quantities if q is not None and u is not None)
    out: list[Decimal | None] = []
    for q, u in quantities:
        if q is None or u is None:
            out.append(None)
            continue
        try:
            out.append(convert(q, u, target))
        except ValueError as exc:
            raise MixedUnitsError(sorted(units)) from exc
    return out


def apportion(total: Decimal, figures: Sequence[Decimal], currency: str) -> list[Decimal]:
    """`total` spread over `figures` (all >= 0, sum > 0): each share rounded half up to the
    currency's minor unit, the remainder on the largest figure (ties: the first). A negative
    total (a credit) is spread as its absolute value and every share negated, so the shares
    always add up to the total exactly and each has the total's sign or is zero."""
    if not figures:
        raise ValueError("nothing to apportion over")
    if any(f < 0 for f in figures):
        raise ValueError("figures can't be negative")
    total = round_money(total, currency)
    if total < 0:
        # ZERO - share: a zero share stays 0, never -0.
        return [ZERO - share for share in apportion(-total, figures, currency)]
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        whole = sum(figures, ZERO)
        if whole <= 0:
            raise ValueError("the figures must add up to more than zero")
        shares = [round_money(total * f / whole, currency) for f in figures]
        remainder = total - sum(shares, ZERO)
        order = sorted(range(len(figures)), key=lambda i: (-figures[i], i))
        if shares[order[0]] + remainder >= 0:
            shares[order[0]] += remainder
            return shares
        # A tiny total over many lines rounds up past itself (0.05 over 7 lines is 0.01 each):
        # take the excess back one minor unit at a time, largest lines first, never below zero.
        digits = minor_units(currency)
        quantum = Decimal(1).scaleb(-(2 if digits is None else digits))
        for i in order:
            if remainder >= 0:
                break
            if shares[i] >= quantum:
                shares[i] -= quantum
                remainder += quantum
    return shares


def compute(
    lines: Sequence[LineFacts],
    costs: Mapping[Component, Decimal],
    *,
    basis: Basis,
    currency: str,
) -> LandedCostResult:
    """Every component of `costs` (missing ones are zero) spread over `lines` by their figure."""
    missing = [ln.line_no for ln in lines if ln.figure is None or ln.figure < 0]
    if missing:
        raise BasisMissingError(basis, missing)
    figures = [ln.figure for ln in lines if ln.figure is not None]
    if lines and sum(figures, ZERO) <= 0:
        raise BasisMissingError(basis, [ln.line_no for ln in lines])
    totals: dict[Component, Decimal] = {
        c: round_money(costs.get(c, ZERO), currency) for c in COMPONENTS
    }
    per_line: list[dict[Component, Decimal]] = [{} for _ in lines]
    for component in COMPONENTS:
        shares = apportion(totals[component], figures, currency) if lines else []
        for i, share in enumerate(shares):
            per_line[i][component] = share
    out: list[LineCost] = []
    for facts, amounts in zip(lines, per_line, strict=True):
        landed = facts.goods_value + sum(amounts.values(), ZERO)
        unit_cost: Decimal | None = None
        if facts.quantity is not None and facts.quantity > 0:
            with localcontext() as ctx:
                ctx.prec = _PRECISION
                unit_cost = (landed / facts.quantity).quantize(
                    UNIT_COST_PLACES, rounding=ROUND_HALF_UP
                )
        out.append(LineCost(facts, amounts, landed, unit_cost))
    goods = sum((ln.goods_value for ln in lines), ZERO)
    return LandedCostResult(
        lines=tuple(out),
        goods_value=goods,
        totals=totals,
        landed_total=goods + sum(totals.values(), ZERO),
    )
