"""DATA-003: split CIF invoice, bank draw and separate commission."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.compose_constants import ComposeDocType
from app.repositories.compose import ComposeLookupRepository
from app.services.commission_accrual_service import rate_commission
from app.services.compose.context import amount_drawn, build_view
from app.services.compose.loader import Loaded, SnapshotLoader
from app.services.compose.rendering import builtin, render
from app.services.compose.sample import sample_context


async def test_first_half_reserves_advance_for_uncreated_shipment() -> None:
    sid = uuid4()
    db = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.tuples.return_value.all.return_value = [(sid, Decimal(14300), None, Decimal(8940))]
    db.execute.return_value = result
    repo = ComposeLookupRepository(db)
    assert await repo.advance_for_shipment(uuid4(), "USD", sid, Decimal(28600)) == Decimal(4470)


async def test_split_charges_and_draw_reconcile() -> None:
    ctx = sample_context(ComposeDocType.CI)
    repos = MagicMock()
    repos.lookups.sales_order_lines = AsyncMock(return_value=[MagicMock(line_total=Decimal(28600))])
    first, second = uuid4(), uuid4()
    repos.lookups.shipment_values = AsyncMock(
        return_value={first: Decimal(14300), second: Decimal(14300)}
    )
    loader = SnapshotLoader(repos, uuid4())
    order = MagicMock(
        id=uuid4(),
        currency="USD",
        freight_amount=Decimal(1100),
        insurance_total=Decimal(100),
        discount_total=Decimal(0),
    )
    line = ctx.master.lines[0].model_copy(
        update={
            "amount": Decimal("1.43") * 10000,
            "unit": "KGM",
            "quantity": Decimal(10000),
            "unit_price": Decimal("1.43"),
            "packages_count": 400,
        }
    )
    db = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    db.execute.return_value = result
    repo = ComposeLookupRepository(db)
    commission = Decimal(0)
    for sid in (first, second):
        result.tuples.return_value.all.return_value = [
            (
                first,
                Decimal(14300),
                Decimal(4470) if sid == second else None,
                Decimal(4470) if sid == second else Decimal(8940),
            ),
            (second, Decimal(14300), None, Decimal(4470) if sid == second else Decimal(8940)),
        ]
        advance = await repo.advance_for_shipment(order.id, "USD", sid, Decimal(28600))
        assert advance == 4470
        master = ctx.master.model_copy(
            update={"currency": "USD", "lines": [line], "advance_received": advance}
        )
        loaded = Loaded(master, MagicMock(id=sid), order, None, None)
        totals = await loader._order_charges(loaded)
        assert totals is not None
        assert (totals.goods, totals.freight, totals.insurance, totals.total) == (
            14300,
            550,
            50,
            14900,
        )
        master = master.model_copy(update={"totals": totals})
        assert amount_drawn(master) == 10430
        html = render(
            builtin(ComposeDocType.CI).source, build_view(ctx.model_copy(update={"master": master}))
        )
        for value in ("14,900.00", "4,470.00", "10,430.00"):
            assert value in html
        commission += rate_commission(totals.total, Decimal(2), Decimal(1), "USD")
    assert commission == 596

    order.freight_amount = Decimal("1100.01")
    shares = []
    for sid in (first, second):
        totals = await loader._order_charges(Loaded(master, MagicMock(id=sid), order, None, None))
        assert totals is not None
        assert totals.freight is not None
        shares.append(totals.freight)
    assert shares == [Decimal("550.01"), Decimal("550.00")]
