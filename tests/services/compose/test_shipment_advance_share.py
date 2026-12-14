"""Order advances shown on shipment documents are a preview, never ledger writes."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.compose import ComposeLookupRepository, _held_share


@pytest.mark.parametrize(
    ("currency", "held", "weights", "expected"),
    [
        ("USD", "8940", [14000, 14000], ["4470", "4470"]),
        ("USD", "100", [1, 2, 3], ["16.67", "33.33", "50"]),
        ("JPY", "1", [1, 1], ["1", "0"]),
        ("KWD", "0.001", [1, 1, 1], ["0", "0.001", "0"]),
        ("USD", "6000", [0], ["6000"]),
        ("USD", "0", [1, 1], ["0", "0"]),
    ],
)
def test_shares_reconcile(
    currency: str, held: str, weights: list[int], expected: list[str]
) -> None:
    cargo = {uuid4(): Decimal(weight) for weight in weights}
    shares = [_held_share(Decimal(held), currency, sid, cargo) for sid in cargo]
    assert shares == list(map(Decimal, expected))
    assert sum(shares) == Decimal(held)


async def test_explicit_application_wins_and_only_other_shipments_share_remainder() -> None:
    order, first, second, third = uuid4(), uuid4(), uuid4(), uuid4()
    db = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.tuples.return_value.all.return_value = [
        (first, Decimal(100), Decimal(10), Decimal(60)),
        (second, Decimal(100), None, Decimal(60)),
        (third, Decimal(200), None, Decimal(60)),
    ]
    db.execute.return_value = result
    repo = ComposeLookupRepository(db)
    shares = [
        await repo.advance_for_shipment(order, "USD", sid)
        for sid in (first, second, third, uuid4())
    ]
    assert shares == [10, 20, 40, 0]
    assert db.execute.await_count == 4
    for call in db.execute.await_args_list:
        assert call.args[0].is_select
        call.args[0].compile(dialect=dialect())
