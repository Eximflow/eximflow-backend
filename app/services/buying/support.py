"""Shared plumbing of the buying services (ADRs 0139-0141): audit + events, settings, unit
converters per product, lot reads (with cost redaction) and lot expiry timers."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.core import clock, copy
from app.core.buying_constants import LOT_EXPIRY_TIMER, LotSource, LotStatus
from app.core.exceptions import UnprocessableError
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.buying import Lot, PurchasingSettings, StockMovement
from app.repositories.buying import BuyingRepositories, ProductFacts
from app.repositories.reliability import TimerRepository
from app.schemas.buying import LotRead, StockMovementRead
from app.services.buying.quantities import QuantityError, convert_exact, expiry_state
from app.services.numbering_service import NumberingService
from app.services.product_units import UnitConverter, UnitFacts, with_custom_units

LOT = SubjectType.LOT.value
GOODS_RECEIPT = SubjectType.GOODS_RECEIPT.value
VENDOR_BILL = SubjectType.VENDOR_BILL.value
# Movements shown on a lot's page (STK-02).
MOVEMENTS_SHOWN = 100


def today() -> date:
    return clock.now().date()


def quantity_error(exc: QuantityError) -> UnprocessableError:
    """422 with the stable code and the units involved."""
    details = {k: str(v) for k, v in exc.details.items()}
    if exc.code == "unit_not_convertible":
        message = copy.BUYING["unit_not_convertible"].format(
            from_unit=details.get("from_unit", ""), to_unit=details.get("to_unit", "")
        )
    else:
        message = copy.BUYING["quantity_not_exact"].format(
            quantity=details.get("quantity", ""),
            from_unit=details.get("from_unit", details.get("unit", "")),
            to_unit=details.get("to_unit", details.get("unit", "")),
        )
    return UnprocessableError(message, details={"code": exc.code, **details})


def fmt(value: Decimal) -> str:
    """A quantity as people read it: no trailing zeros, never exponent notation."""
    text = format(value.normalize(), "f")
    return text if text != "-0" else "0"


def lot_available(lot: Lot, on: date) -> Decimal:
    """Free stock of a lot usable on `on` (0 when held, reversed or expired)."""
    if lot.status != LotStatus.AVAILABLE.value:
        return Decimal(0)
    if lot.expires_on is not None and on > lot.expires_on:
        return Decimal(0)
    return lot.on_hand_qty - lot.allocated_qty


class BuyingBase:
    """Common behaviour of the goods receipt, stock and supplier bill services."""

    def __init__(
        self,
        ctx: TenantContext,
        repos: BuyingRepositories,
        numbering: NumberingService,
        *,
        costs_visible: bool,
        suppliers_visible: bool = True,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self._costs_visible = costs_visible
        # Who supplied a lot or a receipt, for roles that hide suppliers (ADR 0145).
        self._suppliers_visible = suppliers_visible

    async def _live_location(
        self, location_id: uuid.UUID, *, entity_id: uuid.UUID | None
    ) -> uuid.UUID:
        """A live location, of `entity_id` when one is given (422 otherwise, ADR 0130); returns
        the location's entity."""
        location = await self._r.lookups.location(location_id)
        if location is None or (entity_id is not None and location.entity_id != entity_id):
            raise UnprocessableError(
                copy.LOCATIONS["invalid"],
                details={"code": "location_invalid", "location_id": str(location_id)},
            )
        return location.entity_id

    async def _log(
        self,
        *,
        action: str,
        subject_type: str,
        subject_id: uuid.UUID,
        summary: str,
        event: str,
        payload: dict[str, Any] | None = None,
        changes: dict[str, Any] | None = None,
    ) -> None:
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=subject_type,
            subject_id=subject_id,
            summary=summary[:500],
            changes=changes,
        )
        await self._r.events.append(
            self._ctx,
            type=event,
            subject_type=subject_type,
            subject_id=subject_id,
            payload=payload,
        )

    async def _settings(self, *, lock: bool = False) -> PurchasingSettings:
        return await self._r.settings.ensure(self._ctx.tenant_id, lock=lock)

    async def _converters(
        self, products: Mapping[uuid.UUID, ProductFacts]
    ) -> dict[uuid.UUID, UnitConverter]:
        """A unit converter per product: its typed conversions and the reference SI factors."""
        if not products:
            return {}
        reference = with_custom_units(
            {
                u.code: UnitFacts(u.code, u.kind, u.factor_to_base)
                for u in await self._r.lookups.reference_units()
            },
            await self._r.lookups.custom_units(),
        )
        rows = await self._r.lookups.product_units(list(products))
        return {
            pid: UnitConverter(p.unit, {r.unit: r.factor for r in rows.get(pid, [])}, reference)
            for pid, p in products.items()
        }

    @staticmethod
    def _convert(
        quantity: Decimal, from_unit: str, to_unit: str, converter: UnitConverter
    ) -> Decimal:
        try:
            return convert_exact(quantity, from_unit, to_unit, converter)
        except QuantityError as exc:
            raise quantity_error(exc) from exc

    def _touch(self, obj: Any) -> None:
        obj.version += 1
        obj.updated_by = self._ctx.actor_id

    # ------------------------------------------------------------ lots

    async def _movement(
        self,
        lot: Lot,
        *,
        kind: str,
        quantity: Decimal,
        occurred_on: date,
        reason: str | None = None,
        reference: str | None = None,
        goods_receipt_id: uuid.UUID | None = None,
        allocation_id: uuid.UUID | None = None,
    ) -> StockMovement:
        """Append to the ledger; `lot.on_hand_qty` must already hold the new balance."""
        return await self._r.movements.add(
            StockMovement(
                tenant_id=self._ctx.tenant_id,
                lot_id=lot.id,
                product_id=lot.product_id,
                kind=kind,
                quantity=quantity,
                unit=lot.unit,
                balance_after=lot.on_hand_qty,
                occurred_on=occurred_on,
                reason=reason,
                reference=reference,
                goods_receipt_id=goods_receipt_id,
                allocation_id=allocation_id,
                created_by=self._ctx.actor_id,
            )
        )

    async def _lot_reads(self, lots: Sequence[Lot]) -> list[LotRead]:
        if not lots:
            return []
        settings = await self._settings()
        products = await self._r.lookups.products([lot.product_id for lot in lots])
        names = await self._r.lookups.party_names([lot.supplier_id for lot in lots])
        receipts = await self._r.lookups.receipt_refs(
            [lot.goods_receipt_id for lot in lots if lot.goods_receipt_id is not None]
        )
        jobs = await self._r.lookups.job_receipts(
            [lot.id for lot in lots if lot.source == LotSource.JOB_WORK]
        )
        on = today()
        return [
            lot_read(
                lot,
                product=products.get(lot.product_id),
                job_receipt=jobs.get(lot.id),
                supplier_name=names.get(lot.supplier_id) if lot.supplier_id else None,
                receipt_ref=receipts.get(lot.goods_receipt_id) if lot.goods_receipt_id else None,
                on=on,
                alert_days=settings.expiry_alert_days,
                costs_visible=self._costs_visible,
                suppliers_visible=self._suppliers_visible,
            )
            for lot in lots
        ]


def lot_read(
    lot: Lot,
    *,
    product: ProductFacts | None,
    supplier_name: str | None,
    receipt_ref: str | None,
    on: date,
    alert_days: int,
    costs_visible: bool,
    suppliers_visible: bool = True,
    job_receipt: tuple[uuid.UUID, uuid.UUID] | None = None,
) -> LotRead:
    state = expiry_state(lot.expires_on, on, alert_days)
    read = LotRead.model_validate(lot).model_copy(
        update={
            "product_sku": product.sku if product else None,
            "product_name": product.name if product else None,
            "status_label": copy.LOT_STATUS_LABELS.get(lot.status, lot.status),
            "expiry_state": state,
            "expiry_state_label": copy.EXPIRY_STATE_LABELS[state.value],
            "supplier_name": supplier_name,
            "goods_receipt_ref": receipt_ref,
            "job_work_order_id": job_receipt[0] if job_receipt else None,
            "job_work_receipt_id": job_receipt[1] if job_receipt else None,
            "available_qty": lot_available(lot, on),
            "costs_visible": costs_visible,
        }
    )
    if not suppliers_visible:
        read = read.model_copy(update={"supplier_id": None, "supplier_name": None})
    if costs_visible:
        return read
    # The purchase price is a cost (ADR 0025).
    return read.model_copy(update={"unit_cost": None, "cost_currency": None})


def movement_read(m: StockMovement) -> StockMovementRead:
    return StockMovementRead.model_validate(m).model_copy(
        update={"kind_label": copy.MOVEMENT_LABELS.get(m.kind, m.kind)}
    )


# ---------------------------------------------------------------- expiry timers (ADR 0140 §6)


def expiry_offsets(expires_on: date, on: date, alert_days: int) -> list[tuple[int, date]]:
    """(days before expiry, alert day) to schedule: alerts still ahead of `on`, plus the most
    recent one already due (so a lot recorded late still raises one alert, not several)."""
    offsets = sorted({alert_days, 0}, reverse=True)
    days = [(o, expires_on - timedelta(days=o)) for o in offsets]
    ahead = [(o, d) for o, d in days if d > on]
    due = [(o, d) for o, d in days if d <= on]
    return ([due[-1]] if due else []) + ahead


async def schedule_expiry(
    timers: TimerRepository,
    ctx: TenantContext,
    lot: Lot,
    *,
    alert_days: int,
) -> None:
    """Timers for a lot's expiry alerts; earlier ones for this lot are cancelled first."""
    await timers.cancel_for_subject(LOT, lot.id)
    if lot.expires_on is None or lot.status == LotStatus.REVERSED.value:
        return
    now = clock.now()
    for offset, day in expiry_offsets(lot.expires_on, now.date(), alert_days):
        due_at = max(datetime.combine(day, time(0), tzinfo=UTC), now)
        iso = lot.expires_on.isoformat()
        await timers.schedule(
            tenant_id=ctx.tenant_id,
            kind=LOT_EXPIRY_TIMER,
            subject_type=LOT,
            subject_id=lot.id,
            due_at=due_at,
            payload={"expires_on": iso, "offset": offset},
            dedupe_key=f"{LOT_EXPIRY_TIMER}:{lot.id}:{iso}:{offset}",
            # The same date set again (A -> B -> A) brings its cancelled alerts back.
            rearm=True,
        )


def ids(values: Iterable[uuid.UUID | None]) -> list[uuid.UUID]:
    return list(dict.fromkeys(v for v in values if v is not None))
