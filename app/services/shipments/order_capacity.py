"""Reserve only uncommitted order quantities, in the order line's unit."""

from decimal import Decimal
from uuid import UUID

from app.core import copy
from app.core.exceptions import ConflictError, NotFoundError
from app.models.orders import SalesOrderLine
from app.repositories.shipment import ShipmentLineRepository
from app.validators.units import IncompatibleUnitsError, convert


def in_unit(qty: Decimal, unit: str, expected: str) -> Decimal:
    if unit == expected:
        return qty
    try:
        return convert(qty, unit, expected)
    except (IncompatibleUnitsError, ValueError) as exc:
        raise ConflictError(
            copy.SALES["unit_mismatch"].format(unit=unit, expected=expected),
            details={"code": "sales_order_unit_mismatch"},
        ) from exc


async def remaining(
    lines: ShipmentLineRepository, line: SalesOrderLine, exclude: UUID | None = None
) -> Decimal:
    """Caller holds the order lock. Exclude the previous amount when replacing a row."""
    balance = line.quantity - line.cancelled_qty - line.opening_shipped_qty
    for qty, unit in await lines.allocations(line.id, exclude):
        balance -= in_unit(qty, unit, line.unit)
    return balance


async def check_capacity(
    lines: ShipmentLineRepository,
    order_id: UUID | None,
    line_id: UUID | None,
    quantity: Decimal,
    unit: str,
    exclude: UUID | None = None,
) -> None:
    if line_id is None:
        return
    line = await lines.lock_order_line(line_id)
    if line is None or (order_id is not None and order_id != line.sales_order_id):
        raise NotFoundError(copy.SALES["line_not_found"])
    available = await remaining(lines, line, exclude)
    if in_unit(quantity, unit, line.unit) > available:
        raise ConflictError(
            copy.SHIPMENT["order_excess"].format(
                line=line.line_no,
                qty=format(max(available, Decimal(0)).normalize(), "f"),
                unit=line.unit,
            ),
            details={
                "code": "sales_order_over_allocated",
                "line_no": line.line_no,
                "available": format(max(available, Decimal(0)), "f"),
                "unit": line.unit,
            },
        )
