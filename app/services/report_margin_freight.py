"""The figures of the margin and freight reports that come from the shipment-costs and margin
services (#313, ADR 0394, ADR 0371): one definition of margin, so a report row equals
`GET /shipments/{id}/costs` and `/margin` for the same shipment.

Both services work one shipment at a time, so the report runs them for each shipment its filters
keep and hands the results to the report SQL as a VALUES table (`ReportSqlContext.params`); the
engine then filters, sorts, pages, groups and totals them in SQL. The shipments are chosen in SQL
first (the report's own source, filters minus the ones on computed columns); a set above
`REPORT_MARGIN_MAX_SHIPMENTS` is refused (422 `report_too_large`) so a request stays bounded.
A caller who may not see costs or margins gets no figures: the service hides them as the
endpoints do, and the report drops those columns before this runs.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Final

from app.core.access_policy import AccessPolicy
from app.core.permissions import Permission
from app.repositories.margin import MarginRepository
from app.repositories.payments import PaymentRepositories
from app.repositories.reports import ReportRepository
from app.repositories.shipment_costs import ShipmentCostsRepository
from app.schemas.margin import MarginRead
from app.schemas.shipment_costs import ShipmentCostsRead
from app.services.margin_service import MarginService
from app.services.pricing import round_money
from app.services.realised_fx_service import RealisedFxCalculator
from app.services.shipment_costs_service import ShipmentCostsService

ZERO: Final = Decimal(0)

# Shipment-cost category -> the group a variance is attributed to and the freight report's
# columns: freight and "local charges" (ADR 0394, orchestrator decision on #313).
GROUP_OF_CATEGORY: Final[dict[str, str]] = {
    "product_cost": "purchase",
    "freight": "freight",
    "transport": "local",
    "port": "local",
    "customs_broker": "local",
    "inspection": "local",
    "insurance": "other",
    "bank_charges": "other",
    "other": "other",
}
# Order of the groups when two differ by the same amount.
DRIVER_ORDER: Final[tuple[str, ...]] = ("purchase", "freight", "local", "fx", "other")

type FactRow = tuple[Any, ...]


class _CachedCosts(ShipmentCostsService):
    """The shipment-costs read once per shipment: the margin service reads it again."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._seen: dict[uuid.UUID, ShipmentCostsRead] = {}

    async def get(self, shipment_id: uuid.UUID) -> ShipmentCostsRead:
        if shipment_id not in self._seen:
            self._seen[shipment_id] = await super().get(shipment_id)
        return self._seen[shipment_id]


def _by_group(costs: ShipmentCostsRead, base: str) -> dict[str, dict[str, Decimal]]:
    """Costed and actual amount per group in the base currency, converted as the margin does (the
    rate each item names, rounded once); an item without a rate is left out."""
    out: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"costed": ZERO, "actual": ZERO})
    seen: dict[str, set[str]] = defaultdict(set)
    for item in costs.items:
        if item.fx_rate is None:
            continue
        group = GROUP_OF_CATEGORY[item.category]
        rate = Decimal(item.fx_rate)
        for side in ("costed", "actual"):
            money = getattr(item, side)
            if money is not None:
                out[group][side] += round_money(money.amount * rate, base)
                seen[group].add(side)
    # A side nothing was recorded on stays absent from the group's figures.
    for group, sides in seen.items():
        for side in ("costed", "actual"):
            if side not in sides:
                out[group].pop(side, None)
    return out


# Margin cost line -> the group a variance is attributed to (the lines the variance is made of;
# bank charges and port charges fall in `other`).
LINE_GROUP: Final[dict[str, str]] = {
    "product_cost": "purchase",
    "freight": "freight",
    "customs_broker": "local",
    "inland": "local",
    "inspection": "local",
    "insurance": "other",
    "bank_charges": "other",
    "other": "other",
}


def variance_and_driver(read: MarginRead) -> tuple[Decimal | None, str | None]:
    """Costed cost less actual cost, plus the realised FX (a gain adds, a loss takes off), and the
    group whose lines (or the FX) move it most. Null unless both sides have cost lines; `none` when
    the variance is zero. The groups are built from the margin's own cost lines, so they add up to
    the variance."""
    costed, actual = _cost_sum(read, "costed"), _cost_sum(read, "actual")
    if costed is None or actual is None:
        return None, None
    diffs: dict[str, Decimal] = {g: ZERO for g in DRIVER_ORDER}
    for line in read.lines:
        group = LINE_GROUP.get(line.key)
        if group is not None:
            diffs[group] += (line.costed or ZERO) - (line.actual or ZERO)
    fx = next((x for x in read.lines if x.key == "fx"), None)
    if fx is not None and fx.actual is not None:
        diffs["fx"] = -fx.actual if fx.kind == "cost" else fx.actual
    variance = sum(diffs.values(), ZERO)
    best = max(DRIVER_ORDER, key=lambda g: (abs(diffs[g]), -DRIVER_ORDER.index(g)))
    if variance == 0 or diffs[best] == 0:
        return variance, "none"
    return variance, best


def _line(read: MarginRead, key: str, side: str) -> Decimal | None:
    found = next((x for x in read.lines if x.key == key), None)
    return None if found is None else getattr(found, side)


def _cost_sum(read: MarginRead, side: str) -> Decimal | None:
    """Total of the cost lines of one side (the margin's own cost lines, `fx` excluded)."""
    amounts = [
        getattr(x, side)
        for x in read.lines
        if x.kind == "cost" and x.key != "fx" and getattr(x, side) is not None
    ]
    return sum(amounts, ZERO) if amounts else None


class MarginFreightFacts:
    def __init__(
        self, reports: ReportRepository, tenant_id: uuid.UUID, policy: AccessPolicy, base: str
    ) -> None:
        self._base = base
        # No field hiding here: see `margin`. `policy` is the caller's, kept for the signature.
        policy = AccessPolicy(frozenset(Permission), frozenset())
        repos = PaymentRepositories.on(reports.db)
        costs_repo = ShipmentCostsRepository(reports.db)
        self._costs = _CachedCosts(tenant_id, costs_repo, policy)
        self._margin = MarginService(
            tenant_id,
            MarginRepository(reports.db),
            self._costs,
            costs_repo,
            RealisedFxCalculator(repos.realised_fx, repos.fx_rates),
            repos.realised_fx,
            policy,
        )

    def _money(self, value: Decimal | None) -> Decimal | None:
        return None if value is None else round_money(value, self._base)

    async def margin(self, ids: Sequence[uuid.UUID]) -> list[FactRow]:
        """One row per shipment, in the order of `MARGIN_FACT_COLUMNS` (sources.py). The services
        run without field hiding: each column of the report is shown only to a caller whose own
        policy shows it (the report removes the others before they are selected, never
        null-filled), so costs, revenue and margins each follow their own rule."""
        rows: list[FactRow] = []
        for sid in ids:
            read = await self._margin.shipment(sid)
            revenue = _line(read, "revenue", "actual")
            if revenue is None:
                revenue = _line(read, "revenue", "costed")
            variance, driver = variance_and_driver(read)
            rows.append(
                (
                    sid,
                    self._money(revenue),
                    self._money(_cost_sum(read, "costed")),
                    read.costed_margin_pct,
                    self._money(_cost_sum(read, "actual")),
                    read.actual_margin_pct,
                    self._money(variance),
                    driver,
                )
            )
        return rows

    async def freight(self, ids: Sequence[uuid.UUID]) -> list[FactRow]:
        """Actual freight and local charges per shipment whose costs the caller may see, in the
        order of `FREIGHT_FACT_COLUMNS`; None where nothing was billed in the group."""
        rows: list[FactRow] = []
        for sid in ids:
            costs = await self._costs.get(sid)
            if not costs.visible:
                continue
            groups = _by_group(costs, self._base)
            rows.append(
                tuple(
                    [sid]
                    + [
                        self._money(groups[g]["actual"]) if "actual" in groups.get(g, {}) else None
                        for g in ("freight", "local")
                    ]
                )
            )
        return rows
