"""Job work and subcontracting (BM-74, JW-01/JW-02; ADR 0414).

An exporter sends its own material to a job worker (dyeing, milling, coating, packing) and gets
processed goods back. A job work order records:

- **issues**: material sent, each from a lot (the lot loses it through an `issue_job_work` stock
  movement, refused beyond the lot's free stock: 422 `lot_insufficient`) or not tracked in stock,
  with the outward challan number, the goods class (inputs or capital goods) and, when the home
  country's pack sets a return period, the date it is due back (a reminder 30 days before and on
  the day; a notification only).
- **receipts**: what came back, in lines of processed goods (`output`), `scrap` and
  `returned_material`. Every line names the issues it settles (consumptions: quantity and process
  loss); an issue's open balance (sent - settled) can't go below zero (422
  `issue_balance_exceeded`). Output and returned material become lots (`LotSource.job_work`);
  scrap does when its product is kept in stock. The output lot's unit cost is the consumed
  material's cost (the issue lots' costs, copied when the material left) plus the job-work charge
  for that quantity, in the order's currency; when a cost or an exchange rate is missing the cost
  stays null and the line says `cost_incomplete`.
- **balance**: per material sent: consumed, scrap, returned, loss, still open, and the loss % of
  what was sent; above `allowed_loss_pct` the balance is `warn`.
- **bills**: the job worker bills the charge through a service vendor bill (cost category
  `processing`); the order links its bills.

Status: `draft -> issued -> in_process -> partly_received -> completed`, or `cancelled` (only while
nothing is still at the job worker). The first issue moves a draft to `issued`; receipts move the
order to `partly_received` and, once the expected output arrived and every issue is settled (no
material still at the job worker), `completed`. Completing by hand also needs every issue settled
(409 `transition_not_allowed`), so a completed order never holds material it can't receive.

Order of answers in a write (lessons from review): 404, then status (409), then `If-Match` (412),
then the input (422). Every write records an audit entry and a domain event.
"""

from __future__ import annotations

import builtins
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from app.core import clock, copy
from app.core.buying_constants import VendorBillKind, VendorBillStatus
from app.core.config import get_settings
from app.core.constants import ActorType, AuditAction, PartyRole
from app.core.diff import changes_between
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.ids import new_id
from app.core.localization import copy_language
from app.core.logging import get_logger
from app.core.order_constants import (
    JOB_WORK_ISSUABLE,
    JOB_WORK_RECEIVABLE,
    JOB_WORK_REMINDER_DAYS,
    JOB_WORK_RETURN_TIMER,
    JOB_WORK_SERIES,
    JOB_WORK_SUBJECT,
    JOB_WORK_TRANSITIONS,
    JobWorkBalanceResult,
    JobWorkChargeBasis,
    JobWorkGoodsClass,
    JobWorkLineKind,
    JobWorkStatus,
)
from app.core.permissions import Permission
from app.core.record_constants import (
    NOTIFICATION_EMAIL_KIND,
    NOTIFICATION_EMAIL_SUBJECT,
    NotificationKind,
)
from app.core.sales_constants import FX_MAX_AGE_DAYS
from app.core.tenancy import TenantContext
from app.models.job_work import (
    JobWorkConsumption,
    JobWorkIssue,
    JobWorkOrder,
    JobWorkOrderBill,
    JobWorkReceipt,
    JobWorkReceiptLine,
)
from app.models.notification import Notification
from app.packs.base import CountryPack
from app.packs.registry import get_pack
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.identity import TenantRepository
from app.repositories.job_work import JobWorkRepository
from app.repositories.notification import NotificationPreferenceRepository, NotificationRepository
from app.repositories.payments import FxRateRepository
from app.repositories.records import MemberDirectory
from app.repositories.reliability import OutboxRepository, TimerRepository
from app.schemas.job_work import (
    JobWorkBalance,
    JobWorkBillLink,
    JobWorkBillRead,
    JobWorkConsumptionRead,
    JobWorkIssueCreate,
    JobWorkIssueRead,
    JobWorkMaterialBalance,
    JobWorkOrderCreate,
    JobWorkOrderRead,
    JobWorkOrderUpdate,
    JobWorkReceiptCreate,
    JobWorkReceiptLineRead,
    JobWorkReceiptRead,
    JobWorkTransition,
)
from app.schemas.pagination import Page
from app.services.buying.quantities import QuantityError, convert_exact
from app.services.buying.support import expiry_offsets, fmt, quantity_error
from app.services.fx_convert import Converter
from app.services.notification_prefs import channels_for
from app.services.numbering_service import NumberingService
from app.services.payments.matching import FxRate
from app.services.payments.money import fits_minor_unit
from app.services.product_units import UnitConverter
from app.services.stock_service import JobWorkLotIn, JobWorkStock
from app.services.tenant_time import tenant_today
from app.validators.iso import validate_currency

if TYPE_CHECKING:
    from app.repositories.unit_of_work import UnitOfWork
    from app.services.timer_handlers import TimerHandlerRegistry, TimerJob

log = get_logger("job_work")

SUBJECT = JOB_WORK_SUBJECT
ZERO = Decimal(0)
_QTY = Decimal("0.0001")
_AUDITED = (
    "job_worker_id",
    "process",
    "sales_order_id",
    "output_product_id",
    "output_quantity",
    "output_unit",
    "allowed_loss_pct",
    "charge_amount",
    "charge_basis",
    "currency",
    "due_on",
    "status",
    "status_reason",
)


# ================================================================ pure rules


@dataclass(frozen=True)
class IssueFact:
    id: uuid.UUID
    product_id: uuid.UUID
    unit: str
    quantity: Decimal


@dataclass(frozen=True)
class Settlement:
    """Part of one issue a receipt line settled, in the issue's unit."""

    issue_id: uuid.UUID
    kind: JobWorkLineKind
    quantity: Decimal
    loss: Decimal = ZERO


@dataclass
class IssueTotals:
    consumed: Decimal = ZERO
    scrap: Decimal = ZERO
    returned: Decimal = ZERO
    loss: Decimal = ZERO

    @property
    def settled(self) -> Decimal:
        return self.consumed + self.scrap + self.returned + self.loss


def issue_totals(settlements: Iterable[Settlement]) -> dict[uuid.UUID, IssueTotals]:
    out: dict[uuid.UUID, IssueTotals] = defaultdict(IssueTotals)
    for s in settlements:
        t = out[s.issue_id]
        if s.kind is JobWorkLineKind.OUTPUT:
            t.consumed += s.quantity
        elif s.kind is JobWorkLineKind.SCRAP:
            t.scrap += s.quantity
        else:
            t.returned += s.quantity
        t.loss += s.loss
    return out


def loss_pct(loss: Decimal, sent: Decimal) -> Decimal:
    if sent <= 0:
        return ZERO
    return (loss * 100 / sent).quantize(_QTY, ROUND_HALF_UP)


def pct_text(value: Decimal) -> str:
    """3.8 for 3.8000, 3.33 for 3.3333 (two decimals at most)."""
    return fmt(value.quantize(Decimal("0.01"), ROUND_HALF_UP))


def balance_of(
    issues: Sequence[IssueFact],
    settlements: Sequence[Settlement],
    *,
    allowed_loss_pct: Decimal,
    received_output: Decimal,
    expected_output: Decimal,
    output_unit: str,
    names: dict[uuid.UUID, str] | None = None,
) -> JobWorkBalance:
    """The material balance: per material (a product counted in one unit) what was sent and where
    it went. Loss above `allowed_loss_pct` of what was sent is `warn`. Materials in different units
    are never added up: the totals are given only when every material shares one unit."""
    totals = issue_totals(settlements)
    keyed: dict[tuple[uuid.UUID, str], list[IssueFact]] = {}
    for i in issues:
        keyed.setdefault((i.product_id, i.unit), []).append(i)
    materials = []
    for (product_id, unit), group in keyed.items():
        sent = sum((i.quantity for i in group), ZERO)
        t = IssueTotals()
        for i in group:
            it = totals.get(i.id, IssueTotals())
            t.consumed += it.consumed
            t.scrap += it.scrap
            t.returned += it.returned
            t.loss += it.loss
        pct = loss_pct(t.loss, sent)
        materials.append(
            JobWorkMaterialBalance(
                product_id=product_id,
                product_name=(names or {}).get(product_id),
                unit=unit,
                sent=sent,
                consumed=t.consumed,
                scrap=t.scrap,
                returned=t.returned,
                loss=t.loss,
                open=sent - t.settled,
                loss_pct=pct,
                result=(
                    JobWorkBalanceResult.WARN if pct > allowed_loss_pct else JobWorkBalanceResult.OK
                ),
            )
        )
    warned = [m for m in materials if m.result is JobWorkBalanceResult.WARN]
    units = {m.unit for m in materials}
    one = len(units) == 1

    def total(attr: str) -> Decimal | None:
        if not one:
            return None
        return sum((getattr(m, attr) for m in materials), ZERO)

    sent_all, loss_all = total("sent"), total("loss")
    pct_all = (
        loss_pct(loss_all, sent_all) if sent_all is not None and loss_all is not None else None
    )
    message = None
    if warned:
        if len(materials) == 1 and pct_all is not None:
            message = copy.JOB_WORK["loss_warn"].format(
                pct=pct_text(pct_all), allowed=pct_text(allowed_loss_pct)
            )
        else:
            message = copy.JOB_WORK["loss_warn_units"].format(
                allowed=pct_text(allowed_loss_pct),
                materials=", ".join(
                    f"{(names or {}).get(m.product_id, str(m.product_id))} ({m.unit}):"
                    f" {pct_text(m.loss_pct)}%"
                    for m in warned
                ),
            )
    return JobWorkBalance(
        unit=next(iter(units)) if one else None,
        sent=sent_all,
        consumed=total("consumed"),
        scrap=total("scrap"),
        returned=total("returned"),
        loss=loss_all,
        open=total("open"),
        loss_pct=pct_all,
        allowed_loss_pct=allowed_loss_pct,
        result=JobWorkBalanceResult.WARN if warned else JobWorkBalanceResult.OK,
        message=message,
        received_output=received_output,
        expected_output=expected_output,
        output_unit=output_unit,
        materials=materials,
    )


def charge_for(
    amount: Decimal | None,
    basis: str | None,
    *,
    quantity: Decimal,
    order_quantity: Decimal,
    already: Decimal = ZERO,
) -> Decimal:
    """The job-work charge for `quantity` of output (in the order's output unit): per unit, or the
    lump sum's share of the expected output. `already` is the output received before this
    quantity: lump-sum shares never add up to more than the lump sum, so output above the
    expected quantity carries no further charge."""
    if amount is None or basis is None:
        return ZERO
    if basis == JobWorkChargeBasis.PER_UNIT:
        return amount * quantity
    if order_quantity <= 0:
        return ZERO

    def share(received: Decimal) -> Decimal:
        return min(amount, amount * received / order_quantity)

    return share(already + quantity) - share(already)


def material_cost(issue: JobWorkIssue, settled: Decimal) -> tuple[Decimal, str] | None:
    """The cost of `settled` (issue unit) of an issue's material, in the lot's cost currency, from
    the lot cost copied when it left. None when the issue had no lot or the lot no cost."""
    if (
        issue.unit_cost is None
        or issue.cost_currency is None
        or issue.lot_quantity is None
        or issue.quantity <= 0
    ):
        return None
    return issue.unit_cost * issue.lot_quantity * settled / issue.quantity, issue.cost_currency


def unit_cost_of(total: Decimal, quantity: Decimal) -> Decimal:
    return (total / quantity).quantize(_QTY, ROUND_HALF_UP)


def due_back(issued_on: date, period_days: int | None) -> date | None:
    return issued_on + timedelta(days=period_days) if period_days is not None else None


def _makes_lot(
    kind: JobWorkLineKind,
    stocked: bool,
    consumptions: Sequence[JobWorkConsumption],
    issues: dict[uuid.UUID, JobWorkIssue],
) -> bool:
    """Output always becomes a lot; returned material when it was sent from a lot (stock comes
    back where it left); scrap when its product is kept in stock."""
    if kind is JobWorkLineKind.OUTPUT:
        return True
    if kind is JobWorkLineKind.RETURNED_MATERIAL:
        return any(issues[c.issue_id].lot_id is not None for c in consumptions)
    return stocked


def transition_allowed(status: str, to: str) -> bool:
    return JobWorkStatus(to) in JOB_WORK_TRANSITIONS[JobWorkStatus(status)]


def after_receipt(
    status: str, received: Decimal, expected: Decimal, *, material_open: bool = False
) -> JobWorkStatus:
    """Where receipts leave an order: completed once the expected output arrived and no material
    is still at the job worker (every issue settled), partly received once some output did, else
    where it was. An order whose output is in but whose material is still open stays partly
    received, so the rest (scrap, returns, loss) can still be recorded against it."""
    if received >= expected and not material_open:
        return JobWorkStatus.COMPLETED
    if received >= expected:
        return JobWorkStatus.PARTLY_RECEIVED
    if received > 0:
        return JobWorkStatus.PARTLY_RECEIVED
    return JobWorkStatus(status)


def _conflict(code: str, key: str | None = None, **params: object) -> ConflictError:
    return ConflictError(
        copy.JOB_WORK[key or code].format(**params),
        details={"code": code, **{k: str(v) for k, v in params.items()}},
    )


def _unprocessable(code: str, key: str | None = None, **params: object) -> UnprocessableError:
    return UnprocessableError(
        copy.JOB_WORK[key or code].format(**params),
        details={"code": code, **{k: str(v) for k, v in params.items()}},
    )


def _convert(quantity: Decimal, from_unit: str, to_unit: str, converter: UnitConverter) -> Decimal:
    try:
        return convert_exact(quantity, from_unit, to_unit, converter)
    except QuantityError as exc:
        raise quantity_error(exc) from exc


def _snapshot(order: JobWorkOrder) -> dict[str, Any]:
    def s(v: object) -> object:
        if v is None:
            return None
        if isinstance(v, Decimal):
            return fmt(v)
        if isinstance(v, date | uuid.UUID):
            return str(v)
        return v

    return {k: s(getattr(order, k)) for k in _AUDITED}


# ================================================================ the service


@dataclass(frozen=True)
class JobWorkRepositories:
    orders: JobWorkRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    timers: TimerRepository
    fx_rates: FxRateRepository


@dataclass
class _Line:
    """A receipt line checked and costed, before it is written."""

    row: JobWorkReceiptLine
    consumptions: list[JobWorkConsumption] = field(default_factory=list)
    lot_quantity: Decimal = ZERO


class JobWorkService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: JobWorkRepositories,
        numbering: NumberingService,
        stock: JobWorkStock,
        *,
        permissions: frozenset[Permission],
        costs_visible: bool = True,
        packs: Callable[[str | None], CountryPack] | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self._stock = stock
        self._permissions = permissions
        self._costs_visible = costs_visible
        self._packs = packs

    def _pack(self, country: str | None) -> CountryPack:
        # Looked up at call time, so tests can give a pack a return period.
        return (self._packs or get_pack)(country)

    # ================================================================ reads

    async def list(
        self,
        *,
        status: JobWorkStatus | None,
        job_worker_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
    ) -> Page[JobWorkOrderRead]:
        rows, next_cursor = await self._r.orders.search(
            status=status.value if status else None,
            job_worker_id=job_worker_id,
            cursor=cursor,
            limit=limit,
        )
        return Page(items=await self._reads(rows), next_cursor=next_cursor)

    async def get(self, order_id: uuid.UUID) -> JobWorkOrderRead:
        return (await self._reads([await self._require(order_id)]))[0]

    async def _reads(self, rows: Sequence[JobWorkOrder]) -> builtins.list[JobWorkOrderRead]:
        if not rows:
            return []
        repo = self._r.orders
        ids = [r.id for r in rows]
        issues = await repo.issues_for(ids)
        receipts = await repo.receipts_for(ids)
        lines = await repo.lines_for(ids)
        all_lines = [x for ls in lines.values() for x in ls]
        consumptions = await repo.consumptions_for(x.id for x in all_lines)
        bill_ids = await repo.bill_ids_for(ids)
        finance = Permission.FINANCE_READ in self._permissions
        bills = await repo.bills(b for bs in bill_ids.values() for b in bs) if finance else {}
        all_issues = [i for ls in issues.values() for i in ls]
        names = await repo.product_names(
            [r.output_product_id for r in rows]
            + [i.product_id for i in all_issues]
            + [x.product_id for x in all_lines]
        )
        workers = await repo.party_names(r.job_worker_id for r in rows)
        orders = await repo.sales_order_refs(r.sales_order_id for r in rows)
        lots = await repo.lot_refs([i.lot_id for i in all_issues] + [x.lot_id for x in all_lines])
        documents: dict[uuid.UUID, builtins.list[str]] = {}
        out = []
        for r in rows:
            if r.entity_id not in documents:
                country = await repo.home_country(r.entity_id, self._ctx.tenant_id)
                documents[r.entity_id] = self._pack(country).job_work_documents()
            settlements = []
            received = ZERO
            receipt_reads = []
            for rc in receipts[r.id]:
                line_reads = []
                for x in lines.get(rc.id, []):
                    kind = JobWorkLineKind(x.kind)
                    if kind is JobWorkLineKind.OUTPUT:
                        received += x.order_quantity or ZERO
                    cs = consumptions.get(x.id, [])
                    settlements += [
                        Settlement(c.issue_id, kind, c.issue_quantity, c.issue_loss) for c in cs
                    ]
                    line_reads.append(
                        JobWorkReceiptLineRead(
                            id=x.id,
                            line_no=x.line_no,
                            kind=kind,
                            kind_label=copy.JOB_WORK_LINE_KIND_LABELS[x.kind],
                            product_id=x.product_id,
                            product_name=names.get(x.product_id),
                            quantity=x.quantity,
                            unit=x.unit,
                            batch_number=x.batch_number,
                            lot_id=x.lot_id,
                            lot_ref=lots.get(x.lot_id) if x.lot_id else None,
                            unit_cost=x.unit_cost if self._costs_visible else None,
                            cost_currency=x.cost_currency if self._costs_visible else None,
                            cost_incomplete=x.cost_incomplete,
                            consumptions=[
                                JobWorkConsumptionRead(
                                    id=c.id,
                                    issue_id=c.issue_id,
                                    quantity=c.quantity,
                                    unit=c.unit,
                                    loss_quantity=c.loss_quantity,
                                    issue_quantity=c.issue_quantity,
                                    issue_loss=c.issue_loss,
                                )
                                for c in cs
                            ],
                        )
                    )
                receipt_reads.append(
                    JobWorkReceiptRead(
                        id=rc.id,
                        received_on=rc.received_on,
                        return_ref=rc.return_ref,
                        return_date=rc.return_date,
                        location_id=rc.location_id,
                        notes=rc.notes,
                        lines=line_reads,
                        created_at=rc.created_at,
                    )
                )
            totals = issue_totals(settlements)
            issue_reads = []
            for i in issues[r.id]:
                t = totals.get(i.id, IssueTotals())
                issue_reads.append(
                    JobWorkIssueRead(
                        id=i.id,
                        product_id=i.product_id,
                        product_name=names.get(i.product_id),
                        lot_id=i.lot_id,
                        lot_ref=lots.get(i.lot_id) if i.lot_id else None,
                        quantity=i.quantity,
                        unit=i.unit,
                        lot_quantity=i.lot_quantity,
                        lot_unit=i.lot_unit,
                        goods_class=JobWorkGoodsClass(i.goods_class),
                        goods_class_label=copy.JOB_WORK_GOODS_CLASS_LABELS[i.goods_class],
                        issued_on=i.issued_on,
                        dispatch_ref=i.dispatch_ref,
                        due_back_on=i.due_back_on,
                        consumed_quantity=t.consumed,
                        scrap_quantity=t.scrap,
                        returned_quantity=t.returned,
                        loss_quantity=t.loss,
                        open_quantity=i.quantity - t.settled,
                        created_at=i.created_at,
                    )
                )
            balance = balance_of(
                [IssueFact(i.id, i.product_id, i.unit, i.quantity) for i in issues[r.id]],
                settlements,
                allowed_loss_pct=r.allowed_loss_pct,
                received_output=received,
                expected_output=r.output_quantity,
                output_unit=r.output_unit,
                names=names,
            )
            status = JobWorkStatus(r.status)
            out.append(
                JobWorkOrderRead(
                    id=r.id,
                    ref=r.ref,
                    status=status,
                    status_label=copy.JOB_WORK_STATUS_LABELS[r.status],
                    status_reason=r.status_reason,
                    allowed_transitions=sorted(JOB_WORK_TRANSITIONS[status]),
                    job_worker_id=r.job_worker_id,
                    job_worker_name=workers.get(r.job_worker_id),
                    process=r.process,
                    sales_order_id=r.sales_order_id,
                    sales_order_ref=orders.get(r.sales_order_id) if r.sales_order_id else None,
                    output_product_id=r.output_product_id,
                    output_product_name=names.get(r.output_product_id),
                    output_quantity=r.output_quantity,
                    output_unit=r.output_unit,
                    allowed_loss_pct=r.allowed_loss_pct,
                    costs_visible=self._costs_visible,
                    charge_amount=r.charge_amount if self._costs_visible else None,
                    charge_basis=(
                        JobWorkChargeBasis(r.charge_basis)
                        if r.charge_basis and self._costs_visible
                        else None
                    ),
                    currency=r.currency,
                    due_on=r.due_on,
                    issues=issue_reads,
                    receipts=receipt_reads,
                    balance=balance,
                    vendor_bill_ids=bill_ids[r.id],
                    bills=[
                        JobWorkBillRead(
                            id=b.id,
                            ref=b.ref,
                            supplier_bill_number=b.supplier_bill_number,
                            status=b.status,
                            total_amount=b.total_amount,
                            currency=b.currency,
                        )
                        for b in (bills.get(i) for i in bill_ids[r.id])
                        if b is not None
                    ],
                    required_documents=documents[r.entity_id],
                    entity_id=r.entity_id,
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                    version=r.version,
                )
            )
        return out

    async def _fresh(self, order: JobWorkOrder) -> JobWorkOrderRead:
        await self._r.orders.flush()
        await self._r.orders.refresh(order)
        return (await self._reads([order]))[0]

    # ================================================================ create, edit

    async def create(self, data: JobWorkOrderCreate) -> JobWorkOrderRead:
        await self._check_worker(data.job_worker_id)
        await self._check_output(data.output_product_id, data.output_unit)
        entity_id = None
        if data.sales_order_id is not None:
            entity_id = await self._check_sales_order(data.sales_order_id)
        currency = self._check_charge(data.charge_amount, data.charge_basis, data.currency)
        order = await self._r.orders.add(
            JobWorkOrder(
                id=new_id(),
                tenant_id=self._ctx.tenant_id,
                ref=await self._numbering.next(JOB_WORK_SERIES, entity_id=entity_id),
                job_worker_id=data.job_worker_id,
                process=data.process,
                sales_order_id=data.sales_order_id,
                output_product_id=data.output_product_id,
                output_quantity=data.output_quantity,
                output_unit=data.output_unit,
                allowed_loss_pct=data.allowed_loss_pct,
                charge_amount=data.charge_amount,
                charge_basis=data.charge_basis.value if data.charge_basis else None,
                currency=currency,
                due_on=data.due_on,
                status=JobWorkStatus.DRAFT.value,
                entity_id=entity_id,
                version=1,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._r.orders.refresh(order)
        workers = await self._r.orders.party_names([order.job_worker_id])
        await self._audit(
            order,
            AuditAction.CREATE,
            copy.JOB_WORK["created"].format(
                ref=order.ref, worker=workers.get(order.job_worker_id, "")
            ),
            changes_between({}, _snapshot(order), _AUDITED),
        )
        await self._event(order, "job_work.created", job_worker_id=str(order.job_worker_id))
        return await self._fresh(order)

    async def update(
        self, order_id: uuid.UUID, data: JobWorkOrderUpdate, *, expected_version: int
    ) -> JobWorkOrderRead:
        order = await self._locked(order_id)
        if order.status != JobWorkStatus.DRAFT:
            raise _conflict("not_editable", status=order.status)
        ensure_version(expected_version, order.version)
        before = _snapshot(order)
        sent = data.model_fields_set
        if "job_worker_id" in sent and data.job_worker_id is not None:
            await self._check_worker(data.job_worker_id)
            order.job_worker_id = data.job_worker_id
        if "process" in sent and data.process is not None:
            order.process = data.process
        if "sales_order_id" in sent and data.sales_order_id != order.sales_order_id:
            if data.sales_order_id is not None:
                entity = await self._check_sales_order(data.sales_order_id)
                if entity != order.entity_id:
                    # The entity is fixed at creation (ADR 0130).
                    raise _unprocessable("sales_order_not_found")
            order.sales_order_id = data.sales_order_id
        for name in ("output_product_id", "output_quantity", "output_unit", "allowed_loss_pct"):
            if name in sent and getattr(data, name) is not None:
                setattr(order, name, getattr(data, name))
        await self._check_output(order.output_product_id, order.output_unit)
        if "charge_amount" in sent:
            order.charge_amount = data.charge_amount
        if "charge_basis" in sent:
            order.charge_basis = data.charge_basis.value if data.charge_basis else None
        if "currency" in sent:
            order.currency = data.currency or None
        if "due_on" in sent:
            order.due_on = data.due_on
        basis = JobWorkChargeBasis(order.charge_basis) if order.charge_basis else None
        order.currency = self._check_charge(order.charge_amount, basis, order.currency)
        changes = changes_between(before, _snapshot(order), _AUDITED)
        if changes:
            order.version += 1
            order.updated_by = self._ctx.actor_id
            await self._r.orders.flush()
            await self._audit(
                order, AuditAction.UPDATE, copy.JOB_WORK["updated"].format(ref=order.ref), changes
            )
            await self._event(order, "job_work.updated", fields=sorted(changes))
        return await self._fresh(order)

    # ================================================================ issues

    async def add_issue(
        self,
        order_id: uuid.UUID,
        data: JobWorkIssueCreate,
        *,
        expected_version: int | None = None,
    ) -> JobWorkOrderRead:
        order = await self._locked(order_id)
        if JobWorkStatus(order.status) not in JOB_WORK_ISSUABLE:
            raise _conflict("not_editable", "not_issuable", status=order.status)
        if expected_version is not None:
            ensure_version(expected_version, order.version)
        if data.issued_on > tenant_today(await self._r.tenants.get(self._ctx.tenant_id)):
            raise _unprocessable("future_date")
        product = await self._r.orders.product(data.product_id)
        if product is None:
            raise _unprocessable("product_not_found")
        issue = JobWorkIssue(
            id=new_id(),
            tenant_id=self._ctx.tenant_id,
            order_id=order.id,
            product_id=product.id,
            quantity=data.quantity,
            unit=data.unit,
            goods_class=data.goods_class.value,
            issued_on=data.issued_on,
            dispatch_ref=data.dispatch_ref,
            created_by=self._ctx.actor_id,
        )
        if data.lot_id is not None:
            reference = order.ref if not data.dispatch_ref else f"{order.ref} {data.dispatch_ref}"
            issued = await self._stock.issue_to_job_work(
                data.lot_id,
                product_id=product.id,
                quantity=data.quantity,
                unit=data.unit,
                occurred_on=data.issued_on,
                reference=reference,
                reason=copy.JOB_WORK["issue_reason"],
                entity_id=order.entity_id,
            )
            issue.lot_id = issued.lot_id
            issue.lot_quantity = issued.quantity
            issue.lot_unit = issued.unit
            issue.unit_cost = issued.unit_cost
            issue.cost_currency = issued.cost_currency if issued.unit_cost is not None else None
            issue.stock_movement_id = issued.movement_id
        else:
            converter = (await self._stock.unit_converters([product.id]))[product.id]
            _convert(data.quantity, data.unit, product.unit, converter)
        country = await self._r.orders.home_country(order.entity_id, self._ctx.tenant_id)
        period = self._pack(country).job_work_return_period(data.goods_class.value)
        issue.due_back_on = due_back(data.issued_on, period)
        await self._r.orders.add_rows([issue])
        if issue.due_back_on is not None:
            await self._schedule_return(order, issue)
        previous = order.status
        if order.status == JobWorkStatus.DRAFT:
            order.status = JobWorkStatus.ISSUED.value
        order.version += 1
        order.updated_by = self._ctx.actor_id
        await self._r.orders.flush()
        await self._audit(
            order,
            AuditAction.UPDATE,
            copy.JOB_WORK["issued"].format(
                quantity=fmt(data.quantity), unit=data.unit, ref=order.ref
            ),
            {"issues": {"from": None, "to": str(issue.id)}}
            | (
                {"status": {"from": previous, "to": order.status}}
                if previous != order.status
                else {}
            ),
        )
        await self._event(
            order,
            "job_work.material_issued",
            issue_id=str(issue.id),
            product_id=str(issue.product_id),
            lot_id=str(issue.lot_id) if issue.lot_id else None,
            quantity=fmt(issue.quantity),
            unit=issue.unit,
            dispatch_ref=issue.dispatch_ref,
            due_back_on=issue.due_back_on.isoformat() if issue.due_back_on else None,
        )
        if previous != order.status:
            await self._event(order, f"job_work.{order.status}", **{"from": previous})
        return await self._fresh(order)

    async def _schedule_return(self, order: JobWorkOrder, issue: JobWorkIssue) -> None:
        """Reminders that the material is due back: 30 days before and on the day (the most
        recent one already due fires once; none are scheduled twice)."""
        assert issue.due_back_on is not None
        now = clock.now()
        for offset, day in expiry_offsets(issue.due_back_on, now.date(), JOB_WORK_REMINDER_DAYS):
            iso = issue.due_back_on.isoformat()
            await self._r.timers.schedule(
                tenant_id=self._ctx.tenant_id,
                kind=JOB_WORK_RETURN_TIMER,
                subject_type=SUBJECT,
                subject_id=order.id,
                due_at=max(datetime.combine(day, time(0), tzinfo=UTC), now),
                payload={"issue_id": str(issue.id), "due_back_on": iso, "offset": offset},
                dedupe_key=f"{JOB_WORK_RETURN_TIMER}:{issue.id}:{iso}:{offset}",
            )

    # ================================================================ receipts

    async def add_receipt(
        self,
        order_id: uuid.UUID,
        data: JobWorkReceiptCreate,
        *,
        expected_version: int | None = None,
    ) -> JobWorkOrderRead:
        order = await self._locked(order_id)
        if JobWorkStatus(order.status) not in JOB_WORK_RECEIVABLE:
            raise _conflict("not_editable", "not_receivable", status=order.status)
        if expected_version is not None:
            ensure_version(expected_version, order.version)
        if data.received_on > tenant_today(await self._r.tenants.get(self._ctx.tenant_id)):
            raise _unprocessable("future_date")
        repo = self._r.orders
        issues = {i.id: i for i in (await repo.issues_for([order.id]))[order.id]}
        # What earlier receipts settled per issue (the order's lock keeps this current).
        earlier_lines = [x for ls in (await repo.lines_for([order.id])).values() for x in ls]
        used: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for earlier in (await repo.consumptions_for(x.id for x in earlier_lines)).values():
            for done in earlier:
                used[done.issue_id] += done.issue_quantity + done.issue_loss
        product_ids = list(
            {order.output_product_id}
            | {x.product_id for x in data.lines}
            | {i.product_id for i in issues.values()}
        )
        facts = await self._stock.product_facts(product_ids)
        converters = await self._stock.unit_converters(product_ids)
        for x in data.lines:
            if x.product_id not in facts or facts[x.product_id].archived:
                raise _unprocessable("product_not_found")
        stocked = await repo.stocked(
            x.product_id for x in data.lines if x.kind is JobWorkLineKind.SCRAP
        )

        receipt_id = new_id()
        checked: list[_Line] = []
        for no, x in enumerate(data.lines, start=1):
            product = facts[x.product_id]
            line = JobWorkReceiptLine(
                id=new_id(),
                tenant_id=self._ctx.tenant_id,
                receipt_id=receipt_id,
                order_id=order.id,
                line_no=no,
                kind=x.kind.value,
                product_id=product.id,
                quantity=x.quantity,
                unit=x.unit,
                batch_number=x.batch_number,
                cost_incomplete=False,
            )
            item = _Line(row=line)
            if x.kind is JobWorkLineKind.OUTPUT:
                if product.id != order.output_product_id:
                    names = await repo.product_names([order.output_product_id])
                    raise _unprocessable(
                        "output_product_mismatch",
                        product=names.get(order.output_product_id, ""),
                    )
                line.order_quantity = _convert(
                    x.quantity, x.unit, order.output_unit, converters[product.id]
                )
            returned = ZERO
            for c in x.consumptions:
                issue = issues.get(c.issue_id)
                if issue is None:
                    raise _unprocessable("issue_not_found")
                if x.kind is JobWorkLineKind.RETURNED_MATERIAL:
                    if issue.product_id != product.id:
                        names = await repo.product_names([issue.product_id])
                        raise _unprocessable(
                            "returned_product_mismatch", product=names.get(issue.product_id, "")
                        )
                    returned += _convert(c.quantity, c.unit, x.unit, converters[product.id])
                loss = c.loss_quantity or ZERO
                converter = converters[issue.product_id]
                in_issue = _convert(c.quantity, c.unit, issue.unit, converter)
                loss_in_issue = _convert(loss, c.unit, issue.unit, converter) if loss else ZERO
                open_ = issue.quantity - used[issue.id]
                asked = in_issue + loss_in_issue
                if asked > open_:
                    raise UnprocessableError(
                        copy.JOB_WORK["issue_balance_exceeded"].format(
                            open=fmt(open_),
                            unit=issue.unit,
                            issued_on=issue.issued_on.isoformat(),
                            asked=fmt(asked),
                        ),
                        details={
                            "code": "issue_balance_exceeded",
                            "issue_id": str(issue.id),
                            "open": fmt(open_),
                            "asked": fmt(asked),
                            "unit": issue.unit,
                        },
                    )
                used[issue.id] += asked
                item.consumptions.append(
                    JobWorkConsumption(
                        id=new_id(),
                        tenant_id=self._ctx.tenant_id,
                        receipt_line_id=line.id,
                        issue_id=issue.id,
                        quantity=c.quantity,
                        unit=c.unit,
                        loss_quantity=loss,
                        issue_quantity=in_issue,
                        issue_loss=loss_in_issue,
                    )
                )
            if x.kind is JobWorkLineKind.RETURNED_MATERIAL and returned != x.quantity:
                raise _unprocessable(
                    "returned_quantity_mismatch", quantity=fmt(x.quantity), unit=x.unit
                )
            if _makes_lot(x.kind, product.id in stocked, item.consumptions, issues):
                item.lot_quantity = _convert(
                    x.quantity, x.unit, product.unit, converters[product.id]
                )
            checked.append(item)

        location_id = await self._location(order, data.location_id, checked, issues)
        received_before = sum((x.order_quantity or ZERO for x in earlier_lines), ZERO)
        await self._cost(order, checked, issues, data.received_on, received_before)

        receipt = JobWorkReceipt(
            id=receipt_id,
            tenant_id=self._ctx.tenant_id,
            order_id=order.id,
            received_on=data.received_on,
            return_ref=data.return_ref,
            return_date=data.return_date,
            location_id=location_id,
            notes=data.notes,
            created_by=self._ctx.actor_id,
        )
        await repo.add_rows([receipt])
        reference = order.ref if not data.return_ref else f"{order.ref} {data.return_ref}"
        for item in checked:
            if not item.lot_quantity:
                continue
            assert location_id is not None
            item.row.lot_id, _ = await self._stock.receive_from_job_work(
                JobWorkLotIn(
                    product_id=item.row.product_id,
                    quantity=item.row.quantity,
                    unit=item.row.unit,
                    location_id=location_id,
                    entity_id=order.entity_id,
                    supplier_id=order.job_worker_id,
                    received_on=data.received_on,
                    reference=reference,
                    batch_number=item.row.batch_number,
                    unit_cost=item.row.unit_cost,
                    cost_currency=item.row.cost_currency,
                    notes=copy.JOB_WORK["lot_notes"].format(ref=order.ref),
                )
            )
        await repo.add_rows([i.row for i in checked])
        await repo.add_rows([c for i in checked for c in i.consumptions])

        received = received_before + sum((i.row.order_quantity or ZERO for i in checked), ZERO)
        material_open = any(i.quantity - used[i.id] > 0 for i in issues.values())
        previous = order.status
        order.status = after_receipt(
            order.status, received, order.output_quantity, material_open=material_open
        ).value
        order.version += 1
        order.updated_by = self._ctx.actor_id
        await repo.flush()
        changes: dict[str, dict[str, Any]] = {"receipts": {"from": None, "to": str(receipt.id)}}
        if previous != order.status:
            changes["status"] = {"from": previous, "to": order.status}
        await self._audit(
            order,
            AuditAction.UPDATE,
            copy.JOB_WORK["received"].format(ref=order.ref, lines=len(checked)),
            changes,
        )
        await self._event(
            order,
            "job_work.received",
            receipt_id=str(receipt.id),
            return_ref=receipt.return_ref,
            lines=len(checked),
            lot_ids=[str(i.row.lot_id) for i in checked if i.row.lot_id],
        )
        if previous != order.status:
            await self._event(order, f"job_work.{order.status}", **{"from": previous})
        return await self._fresh(order)

    async def _location(
        self,
        order: JobWorkOrder,
        given: uuid.UUID | None,
        lines: Sequence[_Line],
        issues: dict[uuid.UUID, JobWorkIssue],
    ) -> uuid.UUID | None:
        """Where the receipt's lots go: the location given, else the warehouse the material came
        from (the first consumed issue's lot). 422 when a lot is needed and neither is known."""
        if not any(i.lot_quantity for i in lines):
            if given is not None:
                await self._stock.location_entity(given, order.entity_id)
            return given
        location = given
        if location is None:
            for item in lines:
                for c in item.consumptions:
                    lot_id = issues[c.issue_id].lot_id
                    if lot_id is not None:
                        location = await self._stock.lot_place(lot_id)
                    if location is not None:
                        break
                if location is not None:
                    break
        if location is None:
            raise _unprocessable("location_required")
        await self._stock.location_entity(location, order.entity_id)
        return location

    async def _cost(
        self,
        order: JobWorkOrder,
        lines: Sequence[_Line],
        issues: dict[uuid.UUID, JobWorkIssue],
        on: date,
        received_before: Decimal = ZERO,
    ) -> None:
        """Each stocked line's unit cost: the consumed material (loss included) at the issue
        lots' costs, plus, for output, the job-work charge for its quantity, in the order's
        currency (else the material's). Converted at the newest rate within 30 days; a missing
        cost or rate leaves the cost null with `cost_incomplete`. Scrap carries no cost."""
        currencies = {order.currency} | {i.cost_currency for i in issues.values()}
        rates = await self._rates(currencies, on)
        already = received_before  # output charged so far (a lump sum is shared only once)
        for item in lines:
            line = item.row
            kind = JobWorkLineKind(line.kind)
            if kind is JobWorkLineKind.SCRAP or not item.lot_quantity:
                continue
            parts: list[tuple[Decimal, str]] = []
            complete = True
            for c in item.consumptions:
                cost = material_cost(issues[c.issue_id], c.issue_quantity + c.issue_loss)
                if cost is None:
                    complete = False
                else:
                    parts.append(cost)
            if kind is JobWorkLineKind.OUTPUT and order.charge_amount is not None:
                assert order.currency is not None
                assert line.order_quantity is not None
                parts.append(
                    (
                        charge_for(
                            order.charge_amount,
                            order.charge_basis,
                            quantity=line.order_quantity,
                            order_quantity=order.output_quantity,
                            already=already,
                        ),
                        order.currency,
                    )
                )
                already += line.order_quantity
            target = order.currency or (parts[0][1] if parts else None)
            if not complete or target is None:
                line.cost_incomplete = True
                continue
            converter = Converter(rates, target, on)
            total = ZERO
            for amount, currency in parts:
                converted = converter.convert(amount, currency)
                if converted is None:
                    complete = False
                    break
                total += converted.amount
            if not complete:
                line.cost_incomplete = True
                continue
            line.unit_cost = unit_cost_of(total, item.lot_quantity)
            line.cost_currency = target

    async def _rates(self, currencies: Iterable[str | None], on: date) -> builtins.list[FxRate]:
        wanted = sorted({c for c in currencies if c})
        if len(wanted) < 2:
            return []
        rows = await self._r.fx_rates.around(wanted, on=on, max_age_days=FX_MAX_AGE_DAYS)
        return [FxRate(r.base, r.quote, r.rate_date, r.rate, r.id) for r in rows]

    # ================================================================ transitions

    async def transition(
        self, order_id: uuid.UUID, data: JobWorkTransition, *, expected_version: int
    ) -> JobWorkOrderRead:
        order = await self._locked(order_id)
        to = JobWorkStatus(data.to)
        if not transition_allowed(order.status, to.value):
            raise _conflict("transition_not_allowed", status=order.status, to=to.value)
        issues = (await self._r.orders.issues_for([order.id]))[order.id]
        if to is JobWorkStatus.ISSUED and not issues:
            raise _conflict("transition_not_allowed", "no_issues")
        if to in (JobWorkStatus.CANCELLED, JobWorkStatus.COMPLETED) and issues:
            # Neither ends an order while material is still at the job worker: a completed or
            # cancelled order takes no receipts, so that material could never be settled.
            open_ = []
            for i in issues:
                left = i.quantity - await self._r.orders.settled(i.id)
                if left > 0:
                    open_.append(f"{fmt(left)} {i.unit}")
            if open_:
                key = "open_issues" if to is JobWorkStatus.CANCELLED else "material_open"
                raise _conflict("transition_not_allowed", key, open=", ".join(open_))
        # 404 -> 409 -> 412 -> 422: the version is checked before the input.
        ensure_version(expected_version, order.version)
        reason = (data.reason or "").strip() or None
        if to is JobWorkStatus.CANCELLED and reason is None:
            raise _unprocessable("reason_required")
        before = _snapshot(order)
        previous = order.status
        order.status = to.value
        if reason is not None:
            order.status_reason = reason
        order.version += 1
        order.updated_by = self._ctx.actor_id
        await self._r.orders.flush()
        if to is JobWorkStatus.CANCELLED:
            await self._r.timers.cancel_for_subject(SUBJECT, order.id)
        await self._audit(
            order,
            AuditAction.UPDATE,
            copy.JOB_WORK["status_changed"].format(ref=order.ref, status=previous, to=order.status),
            changes_between(before, _snapshot(order), _AUDITED),
        )
        await self._event(order, f"job_work.{order.status}", **{"from": previous})
        return await self._fresh(order)

    # ================================================================ bills

    async def link_bill(
        self,
        order_id: uuid.UUID,
        data: JobWorkBillLink,
        *,
        expected_version: int | None = None,
    ) -> JobWorkOrderRead:
        """Link the job worker's service bill (its processing charge). Linking again changes
        nothing."""
        order = await self._locked(order_id)
        if order.status == JobWorkStatus.CANCELLED:
            raise _conflict("not_editable", "not_linkable")
        if expected_version is not None:
            ensure_version(expected_version, order.version)
        bill = await self._r.orders.vendor_bill(data.vendor_bill_id)
        # A bill of another legal entity is not this order's to link; answered as not found so
        # its kind, supplier and status don't show.
        if bill is None or bill.entity_id != order.entity_id:
            raise NotFoundError(copy.JOB_WORK["bill_not_found"], details={"code": "bill_not_found"})
        if bill.kind != VendorBillKind.SERVICE:
            raise _unprocessable("bill_not_service")
        if bill.supplier_id != order.job_worker_id:
            raise _unprocessable("bill_supplier_mismatch")
        if bill.status == VendorBillStatus.CANCELLED:
            raise _unprocessable("bill_cancelled")
        if await self._r.orders.bill_link(order.id, bill.id) is not None:
            return await self._fresh(order)
        await self._r.orders.add_rows(
            [
                JobWorkOrderBill(
                    tenant_id=self._ctx.tenant_id,
                    order_id=order.id,
                    vendor_bill_id=bill.id,
                    created_by=self._ctx.actor_id,
                )
            ]
        )
        order.version += 1
        order.updated_by = self._ctx.actor_id
        await self._r.orders.flush()
        await self._audit(
            order,
            AuditAction.UPDATE,
            copy.JOB_WORK["bill_linked"].format(bill=bill.ref, ref=order.ref),
            {"vendor_bill_ids": {"from": None, "to": str(bill.id)}},
        )
        await self._event(order, "job_work.bill_linked", vendor_bill_id=str(bill.id))
        return await self._fresh(order)

    async def unlink_bill(
        self, order_id: uuid.UUID, vendor_bill_id: uuid.UUID, *, expected_version: int | None
    ) -> JobWorkOrderRead:
        order = await self._locked(order_id)
        if order.status == JobWorkStatus.CANCELLED:
            raise _conflict("not_editable", "not_unlinkable")
        if expected_version is not None:
            ensure_version(expected_version, order.version)
        link = await self._r.orders.bill_link(order.id, vendor_bill_id)
        if link is None:
            raise NotFoundError(
                copy.JOB_WORK["bill_not_linked"], details={"code": "bill_not_linked"}
            )
        await self._r.orders.remove_bill_link(link.id)
        order.version += 1
        order.updated_by = self._ctx.actor_id
        await self._r.orders.flush()
        bills = await self._r.orders.bills([vendor_bill_id])
        ref = bills[vendor_bill_id].ref if vendor_bill_id in bills else str(vendor_bill_id)
        await self._audit(
            order,
            AuditAction.UPDATE,
            copy.JOB_WORK["bill_unlinked"].format(bill=ref, ref=order.ref),
            {"vendor_bill_ids": {"from": str(vendor_bill_id), "to": None}},
        )
        await self._event(order, "job_work.bill_unlinked", vendor_bill_id=str(vendor_bill_id))
        return await self._fresh(order)

    # ================================================================ guards and helpers

    async def _require(self, order_id: uuid.UUID) -> JobWorkOrder:
        order = await self._r.orders.get_one(order_id)
        if order is None:
            raise NotFoundError(
                copy.JOB_WORK["order_not_found"], details={"code": "order_not_found"}
            )
        return order

    async def _locked(self, order_id: uuid.UUID) -> JobWorkOrder:
        order = await self._r.orders.get_one(order_id, lock=True)
        if order is None:
            raise NotFoundError(
                copy.JOB_WORK["order_not_found"], details={"code": "order_not_found"}
            )
        return order

    async def _check_worker(self, party_id: uuid.UUID) -> None:
        party = await self._r.orders.party(party_id)
        if party is None:
            raise _unprocessable("job_worker_not_found")
        if PartyRole.SUPPLIER.value not in party.roles:
            raise _unprocessable("party_role_mismatch", name=party.display_name or party.legal_name)

    async def _check_output(self, product_id: uuid.UUID, unit: str) -> None:
        product = await self._r.orders.product(product_id)
        if product is None:
            raise _unprocessable("product_not_found")
        converter = (await self._stock.unit_converters([product.id]))[product.id]
        if unit != product.unit and converter.convert(Decimal(1), unit, product.unit) is None:
            raise _unprocessable("unit_not_convertible", unit=unit, product_unit=product.unit)

    async def _check_sales_order(self, sales_order_id: uuid.UUID) -> uuid.UUID:
        order = await self._r.orders.sales_order(sales_order_id)
        if order is None:
            raise _unprocessable("sales_order_not_found")
        return order.entity_id

    @staticmethod
    def _check_charge(
        amount: Decimal | None, basis: JobWorkChargeBasis | None, currency: str | None
    ) -> str | None:
        currency = (currency or "").strip().upper() or None
        if currency is not None and not validate_currency(currency).ok:
            raise _unprocessable("currency_invalid")
        if (amount is None) != (basis is None) or (amount is not None and currency is None):
            raise _unprocessable("charge_incomplete")
        if (
            amount is not None
            and currency is not None
            and basis is JobWorkChargeBasis.LUMP_SUM
            and not fits_minor_unit(amount, currency)
        ):
            raise _unprocessable("amount_precision", currency=currency)
        return currency

    async def _audit(
        self,
        order: JobWorkOrder,
        action: AuditAction,
        summary: str,
        changes: dict[str, dict[str, Any]],
    ) -> None:
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=order.id,
            summary=summary[:500],
            changes=changes,
        )

    async def _event(self, order: JobWorkOrder, type_: str, **extra: Any) -> None:
        await self._r.events.append(
            self._ctx,
            type=type_,
            subject_type=SUBJECT,
            subject_id=order.id,
            payload={
                "label": copy.JOB_WORK_EVENTS[type_],
                "ref": order.ref,
                "status": order.status,
                **extra,
            },
        )


# ================================================================ the return-due reminder

# Who is told: members who record job work.
TRADE = Permission.TRADE_WRITE


async def handle_return_due(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Material sent for job work is due back (30 days before, and on the day): a notification to
    trade members, and an event. Stale (nothing done) when the issue is gone or settled, the
    order cancelled, or the due date changed. Idempotent: notifications carry the timer's key."""
    repo = uow.repo(JobWorkRepository)
    try:
        issue_id = uuid.UUID(str(job.payload.get("issue_id", "")))
    except ValueError:
        log.info("job_work_return_stale", timer_id=str(job.id))
        return
    issue = await repo.issue(issue_id)
    order = await repo.get_one(job.subject_id)
    expected = str(job.payload.get("due_back_on", ""))
    if (
        issue is None
        or order is None
        or issue.order_id != order.id
        or order.status == JobWorkStatus.CANCELLED
        or issue.due_back_on is None
        or issue.due_back_on.isoformat() != expected
    ):
        log.info("job_work_return_stale", timer_id=str(job.id))
        return
    open_ = issue.quantity - await repo.settled(issue.id)
    if open_ <= 0:
        log.info("job_work_return_settled", timer_id=str(job.id))
        return
    key = job.dedupe_key or f"{JOB_WORK_RETURN_TIMER}:{issue.id}:{expected}"
    products = await repo.product_names([issue.product_id])
    workers = await repo.party_names([order.job_worker_id])
    members = await uow.repo(MemberDirectory).with_permission(TRADE)
    if not members:
        return
    prefs = await uow.repo(NotificationPreferenceRepository).for_users([m.user_id for m in members])
    kind = NotificationKind.EXPIRY_REMINDER
    days = (issue.due_back_on - clock.now().date()).days
    email_on = get_settings().mailer_provider != "none"
    notifications = uow.repo(NotificationRepository)
    outbox = uow.repo(OutboxRepository)
    created = 0
    for member in members:
        in_app, email = channels_for(prefs.get(member.user_id), kind)
        email = email and email_on
        if not (in_app or email):
            continue
        # --- #571: the texts in this member's own language (ADR 0419), as `notification_rules`.
        with copy_language(member.language):
            text = copy.NOTIFICATION_TEXT[kind.value]
            if days < 0:
                when = copy.JOB_WORK["return_overdue_when"].format(date=expected)
            elif days == 0:
                when = copy.JOB_WORK["return_due_today"].format(date=expected)
            else:
                when = copy.JOB_WORK["return_due_when"].format(days=days, date=expected)
            what = copy.JOB_WORK["return_due_what"].format(
                issued_on=issue.issued_on.isoformat(), open=fmt(open_), unit=issue.unit
            )
            detail = copy.JOB_WORK["return_due_detail"].format(
                ref=order.ref,
                open=fmt(open_),
                unit=issue.unit,
                product=products.get(issue.product_id, ""),
                worker=workers.get(order.job_worker_id, ""),
                date=issue.due_back_on.strftime("%d %b %Y"),
            )
            title = text["title"].format(record=order.ref, what=what, when=when).strip()[:300]
            body = text["body"].format(detail=detail).strip()[:1000] or None
            footer = copy.NOTIFICATIONS["email_footer"]
        row = await notifications.add_once(
            Notification(
                tenant_id=ctx.tenant_id,
                recipient_id=member.user_id,
                kind=kind.value,
                subject_type=SUBJECT,
                subject_id=order.id,
                title=title,
                body=body,
                dedupe_key=f"{key}:{member.user_id}"[:200],
                in_app=in_app,
                emailed=email,
            )
        )
        if row is None:
            continue
        created += 1
        if email:
            await outbox.enqueue(
                tenant_id=ctx.tenant_id,
                kind=NOTIFICATION_EMAIL_KIND,
                payload={
                    "to": member.email,
                    "subject": title,
                    "body_text": "\n\n".join(p for p in (title, body, footer) if p),
                    "summary": title,
                    "notification_id": str(row.id),
                },
                idempotency_key=f"notification:{row.id}",
                now=row.created_at,
                subject_type=NOTIFICATION_EMAIL_SUBJECT,
                subject_id=row.id,
            )
        if in_app:
            await uow.events.append(
                ctx,
                type="notification.created",
                subject_type="notification",
                subject_id=row.id,
                payload={
                    "notification_id": str(row.id),
                    "kind": row.kind,
                    "title": row.title,
                    "record_type": SUBJECT,
                    "record_id": str(order.id),
                    "audience_user_ids": [str(member.user_id)],
                },
            )
    if created:
        await uow.events.append(
            ctx,
            type=JOB_WORK_RETURN_TIMER,
            subject_type=SUBJECT,
            subject_id=order.id,
            payload={
                "label": copy.JOB_WORK_EVENTS[JOB_WORK_RETURN_TIMER],
                "ref": order.ref,
                "issue_id": str(issue.id),
                "due_back_on": expected,
                "open_quantity": fmt(open_),
                "unit": issue.unit,
                "days_left": days,
                "actor": ActorType.SYSTEM.value,
            },
        )


def register_job_work_timers(registry: TimerHandlerRegistry) -> None:
    registry.register(JOB_WORK_RETURN_TIMER, handle_return_due)
