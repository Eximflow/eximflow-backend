"""Receivables: invoices issued from sales orders, ageing lists and boards, the Payments summary
and each buyer's payment pattern (BUILD_PROMPT §1.4 Payments, §8.10; ADR 0043, 0044)."""

from __future__ import annotations

import builtins
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.customs_constants import CustomsDeclarationStatus
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.order_constants import PricingStatus, SalesOrderStatus
from app.core.pagination import encode_cursor
from app.core.payment_constants import (
    BUCKET_ORDER,
    AgeingBucket,
    InvoiceGroupBy,
    InvoiceKind,
    InvoiceStatus,
    ReminderTone,
)
from app.core.tenancy import TenantContext
from app.models.orders import SalesOrder
from app.models.payments import Invoice
from app.models.tenant import Tenant
from app.repositories.money import FxFilters
from app.repositories.payments import InvoiceFilters, PaymentLookups, PaymentRepositories
from app.schemas.pagination import Page
from app.schemas.payments import (
    AllocationRead,
    BucketTotal,
    CurrencyAmount,
    DeclarationLockRead,
    InvoiceBoard,
    InvoiceCreate,
    InvoiceDetail,
    InvoiceGroup,
    InvoiceNoteRead,
    InvoiceOpening,
    InvoiceRead,
    PatternRead,
    PaymentsSummary,
    ReminderRead,
)
from app.services.money_support import rate_used, stamp_booked_rate
from app.services.numbering_service import NumberingService
from app.services.payments.ageing import due_date_range
from app.services.payments.money import fits_minor_unit
from app.services.payments.patterns import (
    PaymentPattern,
    Settled,
    expected_payment_date,
    payment_pattern,
)
from app.services.payments_support import (
    INVOICE,
    ShipmentSignals,
    allocation_read,
    invoice_read,
    is_open,
    note_read,
    pattern_read,
    schedule_collection,
    tenant_today,
)
from app.services.realised_fx_service import RealisedFxCalculator

BOARD_PER_GROUP = 20
# The document type of the commercial invoice EximFlow draws up (compose `CI`).
PRINTED_INVOICE = "CI"
PATTERN_WINDOW = 12

_COMMERCIAL_FROM = frozenset(
    {
        SalesOrderStatus.CONFIRMED,
        SalesOrderStatus.PARTIALLY_SHIPPED,
        SalesOrderStatus.SHIPPED,
        SalesOrderStatus.CLOSED,
    }
)
_PROFORMA_FROM = frozenset({SalesOrderStatus.PI_ISSUED, SalesOrderStatus.CONFIRMED})


@dataclass(frozen=True)
class InvoiceTotals:
    money_in_motion: list[CurrencyAmount]
    overdue: list[CurrencyAmount]
    ageing: list[BucketTotal]


class ReceivablesService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: PaymentRepositories,
        lookups: PaymentLookups,
        numbering: NumberingService,
        *,
        amounts_visible: bool,
        signals: ShipmentSignals | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._l = lookups
        self._numbering = numbering
        self._visible = amounts_visible
        self._signals = signals

    async def _tenant(self) -> Tenant | None:
        return await self._l.tenants.get(self._ctx.tenant_id)

    # ================================================================ create

    async def create(self, data: InvoiceCreate) -> InvoiceDetail:
        so = await self._l.sales_orders.get_one(data.sales_order_id, lock=True)
        if so is None:
            raise NotFoundError(copy.PAYMENTS["sales_order_not_found"])
        allowed = _PROFORMA_FROM if data.kind is InvoiceKind.PROFORMA else _COMMERCIAL_FROM
        if SalesOrderStatus(so.status) not in allowed:
            raise ConflictError(
                copy.PAYMENTS["order_not_invoiceable"], details={"code": "order_not_invoiceable"}
            )
        if so.pricing_status != PricingStatus.COMPLETE.value or so.total_amount is None:
            raise ConflictError(
                copy.PAYMENTS["order_not_priced"], details={"code": "order_not_priced"}
            )
        shipment_terms = await self.check_shipment(data.shipment_id, so)
        amount = await self._amount(data, so, so.total_amount)
        tenant = await self._tenant()
        issue = data.issue_date or tenant_today(tenant)
        terms: int | None
        if data.due_date is not None:
            due, terms = data.due_date, None
        else:
            terms = data.payment_terms_days
            if terms is None:
                terms = shipment_terms
            if terms is None:
                customer = await self._l.parties.get_live(so.customer_id)
                terms = customer.payment_terms_days if customer is not None else None
            if terms is None:
                terms = 0
            due = issue + timedelta(days=terms)
        if due < issue:
            raise UnprocessableError("The due date can't be before the issue date.")
        draft = data.draft
        invoice = Invoice(
            tenant_id=self._ctx.tenant_id,
            # A draft is numbered when it is finalised (ADR 0102).
            ref=None if draft else await self.next_ref(data.kind, so, shipment=data.shipment_id),
            kind=data.kind.value,
            status=(InvoiceStatus.DRAFT if draft else InvoiceStatus.OPEN).value,
            trade_direction=so.trade_direction,
            sales_order_id=so.id,
            shipment_id=data.shipment_id,
            customer_id=so.customer_id,
            pi_number=so.pi_number,
            buyer_reference=data.buyer_reference or so.customer_po_number,
            currency=so.currency,
            issue_date=issue,
            due_date=due,
            payment_terms_days=terms,
            total_amount=amount,
            settled_amount=Decimal(0),
            credited_amount=Decimal(0),
            debited_amount=Decimal(0),
            outstanding_amount=amount,
            notes=data.notes,
            finalized_at=None if draft else clock.now(),
            created_by=self._ctx.actor_id,
            updated_by=self._ctx.actor_id,
        )
        if not draft:
            # The rate it is booked at in the base currency (ADR 0123 §1).
            await stamp_booked_rate(invoice, tenant, self._r.fx_rates)
        invoice = await self._r.invoices.add(invoice)
        # --- #53 invoice tax: the treatment given, else the seller pack's default (ADR 0281).
        from app.services.invoice_tax.service import InvoiceTaxService

        await InvoiceTaxService.on(self._ctx, self._r.invoices.db).stamp_on_create(
            invoice, data.tax_treatment_code, given="tax_treatment_code" in data.model_fields_set
        )
        # --- #60 invoice tax: issued on create, so the finalise checks run here too.
        if not draft:
            from app.services.invoice_tax.checks import InvoiceTaxGate

            await InvoiceTaxGate(self._ctx, self._r.invoices.db).issue(
                invoice, taken_on=tenant_today(tenant)
            )
            await self._r.invoices.flush()
        event = "invoice.drafted" if draft else "invoice.issued"
        if not draft:
            await schedule_collection(self._ctx, self._l, invoice, tenant)
        await self._l.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=INVOICE,
            subject_id=invoice.id,
            summary=f"Draft invoice for {so.ref}"
            if draft
            else f"Invoice {invoice.ref} issued from {so.ref}",
        )
        await self._l.events.append(
            self._ctx,
            type=event,
            subject_type=INVOICE,
            subject_id=invoice.id,
            payload={"ref": invoice.ref, "label": copy.PAYMENT_EVENTS[event]},
        )
        if self._signals is not None and not draft:
            await self._signals.tracks(invoice.shipment_id)
        await self._r.invoices.refresh(invoice)
        return await self.get(invoice.id)

    async def open_balance(self, data: InvoiceOpening) -> InvoiceDetail:
        """An invoice issued before the workspace started (an open-balance import, ADR 0114 §2):
        numbered as it was, issued, with what was settled before (`total - outstanding`) already
        settled. A named order must be this customer's, in this currency, invoiceable and not
        over-invoiced; a named shipment this customer's (and the order's). Collection timers start
        for an unpaid balance as on issue (steps already past are skipped)."""
        if await self._r.invoices.ref_taken(data.ref):
            raise ConflictError(
                copy.OPENING_BALANCES["invoice_number_taken"].format(number=data.ref),
                details={"code": "invoice_number_taken"},
            )
        customer = await self._l.parties.get_live(data.customer_id)
        if customer is None:
            raise UnprocessableError(
                copy.PAYMENTS["customer_not_found"], details={"code": "customer_not_found"}
            )
        for amount in (data.total_amount, data.outstanding_amount):
            if not fits_minor_unit(amount, data.currency):
                raise UnprocessableError(
                    copy.PAYMENTS["amount_precision"].format(currency=data.currency),
                    details={"code": "amount_precision"},
                )
        so: SalesOrder | None = None
        if data.sales_order_id is not None:
            so = await self._l.sales_orders.get_one(data.sales_order_id, lock=True)
            if so is None:
                raise NotFoundError(copy.PAYMENTS["sales_order_not_found"])
            if so.customer_id != data.customer_id:
                raise ConflictError(
                    copy.PAYMENTS["order_other_customer"],
                    details={"code": "order_other_customer"},
                )
            if so.currency != data.currency:
                raise ConflictError(
                    copy.PAYMENTS["order_other_currency"].format(currency=so.currency),
                    details={"code": "order_other_currency"},
                )
            self.invoiceable(InvoiceKind.COMMERCIAL, so)
            await self.check_within_order(
                InvoiceKind.COMMERCIAL, so, data.total_amount, exclude=uuid.UUID(int=0)
            )
        shipment_terms: int | None = None
        if data.shipment_id is not None:
            shipment = await self._l.shipments.get_live(data.shipment_id)
            if shipment is None:
                raise NotFoundError(copy.PAYMENTS["shipment_not_found"])
            if shipment.customer_id != data.customer_id:
                raise ConflictError(
                    copy.PAYMENTS["shipment_other_customer"],
                    details={"code": "shipment_other_customer"},
                )
            if so is not None and shipment.sales_order_id not in (None, so.id):
                raise ConflictError(
                    copy.PAYMENTS["shipment_other_order"],
                    details={"code": "shipment_other_order"},
                )
            shipment_terms = shipment.payment_terms_days
        terms: int | None = None
        if data.due_date is not None:
            due = data.due_date
        else:
            terms = next(
                (
                    t
                    for t in (data.payment_terms_days, shipment_terms, customer.payment_terms_days)
                    if t is not None
                ),
                0,
            )
            due = data.issue_date + timedelta(days=terms)
        settled = data.total_amount - data.outstanding_amount
        status = (
            InvoiceStatus.OPEN
            if settled == 0
            else InvoiceStatus.PAID
            if data.outstanding_amount == 0
            else InvoiceStatus.PARTIALLY_PAID
        )
        invoice = await self._r.invoices.add(
            Invoice(
                tenant_id=self._ctx.tenant_id,
                ref=data.ref,
                kind=InvoiceKind.COMMERCIAL.value,
                status=status.value,
                trade_direction=so.trade_direction if so is not None else data.trade_direction,
                sales_order_id=data.sales_order_id,
                shipment_id=data.shipment_id,
                customer_id=data.customer_id,
                pi_number=so.pi_number if so is not None else None,
                buyer_reference=data.buyer_reference
                or (so.customer_po_number if so is not None else None),
                currency=data.currency,
                issue_date=data.issue_date,
                due_date=due,
                payment_terms_days=terms,
                total_amount=data.total_amount,
                settled_amount=settled,
                credited_amount=Decimal(0),
                debited_amount=Decimal(0),
                outstanding_amount=data.outstanding_amount,
                notes=data.notes,
                finalized_at=clock.now(),
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        if data.outstanding_amount > 0:
            await schedule_collection(self._ctx, self._l, invoice, await self._tenant())
        await self._l.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=INVOICE,
            subject_id=invoice.id,
            summary=f"Invoice {invoice.ref} imported as an opening balance",
            changes={
                "total_amount": {"from": None, "to": format(data.total_amount, "f")},
                "settled_before_import": {"from": None, "to": format(settled, "f")},
                "outstanding_amount": {"from": None, "to": format(data.outstanding_amount, "f")},
            },
        )
        await self._l.events.append(
            self._ctx,
            type="invoice.imported",
            subject_type=INVOICE,
            subject_id=invoice.id,
            payload={"ref": invoice.ref, "label": copy.PAYMENT_EVENTS["invoice.imported"]},
        )
        if self._signals is not None:
            await self._signals.tracks(invoice.shipment_id)
        await self._r.invoices.refresh(invoice)
        return await self.get(invoice.id)

    async def check_shipment(self, shipment_id: uuid.UUID | None, so: SalesOrder) -> int | None:
        if shipment_id is None:
            return None
        shipment = await self._l.shipments.get_live(shipment_id)
        if shipment is None:
            raise NotFoundError(copy.PAYMENTS["shipment_not_found"])
        if shipment.customer_id != so.customer_id:
            raise ConflictError(
                copy.PAYMENTS["shipment_other_customer"],
                details={"code": "shipment_other_customer"},
            )
        if shipment.sales_order_id is not None and shipment.sales_order_id != so.id:
            raise ConflictError(
                copy.PAYMENTS["shipment_other_order"], details={"code": "shipment_other_order"}
            )
        return shipment.payment_terms_days

    async def _amount(self, data: InvoiceCreate, so: SalesOrder, total: Decimal) -> Decimal:
        if data.amount is not None and not fits_minor_unit(data.amount, so.currency):
            raise UnprocessableError(
                copy.PAYMENTS["amount_precision"].format(currency=so.currency),
                details={"code": "amount_precision"},
            )
        if data.kind is InvoiceKind.PROFORMA:
            default = so.advance_amount if so.advance_amount else total
            amount = data.amount or default
            if amount > total:
                raise ConflictError(
                    copy.PAYMENTS["over_invoiced"].format(remaining=f"{so.currency} {total:,.2f}"),
                    details={"code": "over_invoiced"},
                )
            return amount
        invoiced = await self._r.invoices.invoiced_total(so.id, InvoiceKind.COMMERCIAL)
        remaining = total - invoiced
        amount = data.amount or remaining
        if remaining <= 0 or amount > remaining:
            raise ConflictError(
                copy.PAYMENTS["over_invoiced"].format(
                    remaining=f"{so.currency} {max(remaining, Decimal(0)):,.2f}"
                ),
                details={"code": "over_invoiced"},
            )
        return amount

    async def next_ref(
        self,
        kind: InvoiceKind,
        so: SalesOrder,
        *,
        exclude: uuid.UUID | None = None,
        shipment: uuid.UUID | None = None,
    ) -> str:
        """The number an invoice takes when it is issued: the first proforma of an order
        carries its PI number; a commercial invoice for a shipment whose commercial invoice
        document was already drawn up carries the number printed on it (one invoice, one
        number); everything else comes from the series."""
        if kind is InvoiceKind.PROFORMA:
            issued = await self._r.invoices.invoiced_total(
                so.id, kind, exclude=exclude, drafts=False
            )
            if so.pi_number and issued == 0:
                return so.pi_number
            return await self._numbering.next("proforma", entity_id=so.entity_id)
        if shipment is not None:
            printed = await self._r.invoices.printed_number(shipment, PRINTED_INVOICE)
            if printed and not await self._r.invoices.ref_in_use(printed, exclude=exclude):
                return printed
        # Invoices are numbered in the selling entity's series (GST: per registration).
        return await self._numbering.next("invoice", entity_id=so.entity_id)

    def invoiceable(self, kind: InvoiceKind, so: SalesOrder) -> None:
        """The order may be invoiced in this kind (status and pricing), else 409."""
        allowed = _PROFORMA_FROM if kind is InvoiceKind.PROFORMA else _COMMERCIAL_FROM
        if SalesOrderStatus(so.status) not in allowed:
            raise ConflictError(
                copy.PAYMENTS["order_not_invoiceable"], details={"code": "order_not_invoiceable"}
            )
        if so.pricing_status != PricingStatus.COMPLETE.value or so.total_amount is None:
            raise ConflictError(
                copy.PAYMENTS["order_not_priced"], details={"code": "order_not_priced"}
            )

    async def check_within_order(
        self, kind: InvoiceKind, so: SalesOrder, amount: Decimal, *, exclude: uuid.UUID
    ) -> None:
        """`amount` on top of what else is invoiced (drafts included) stays within the order."""
        assert so.total_amount is not None
        if not fits_minor_unit(amount, so.currency):
            raise UnprocessableError(
                copy.PAYMENTS["amount_precision"].format(currency=so.currency),
                details={"code": "amount_precision"},
            )
        others = (
            Decimal(0)
            if kind is InvoiceKind.PROFORMA
            else await self._r.invoices.invoiced_total(so.id, kind, exclude=exclude)
        )
        remaining = so.total_amount - others
        if amount > remaining:
            raise ConflictError(
                copy.PAYMENTS["over_invoiced"].format(
                    remaining=f"{so.currency} {max(remaining, Decimal(0)):,.2f}"
                ),
                details={"code": "over_invoiced"},
            )

    # ================================================================ read

    async def get(self, invoice_id: uuid.UUID) -> InvoiceDetail:
        invoice = await self._r.invoices.get_one(invoice_id)
        if invoice is None:
            raise NotFoundError(copy.PAYMENTS["invoice_not_found"])
        tenant = await self._tenant()
        today = tenant_today(tenant)
        names = await self._r.invoices.party_names([invoice.customer_id])
        base = invoice_read(
            invoice,
            customer_name=names.get(invoice.customer_id),
            today=today,
            visible=self._visible,
        )
        allocations: builtins.list[AllocationRead] = []
        reversed_: builtins.list[AllocationRead] = []
        adjustments: builtins.list[InvoiceNoteRead] = []
        if self._visible:
            refs = await self._r.invoices.refs([invoice.id])
            for live, target in ((False, allocations), (True, reversed_)):
                for a in await self._r.allocations.for_invoice(invoice.id, reversed_=live):
                    payment = await self._r.payments.get(a.payment_id)
                    currency = payment.currency if payment is not None else invoice.currency
                    target.append(allocation_read(a, payment_currency=currency, invoices=refs))
            notes, _ = await self._r.notes.for_invoice(invoice.id, cursor=None, limit=200)
            adjustments = [note_read(n) for n in notes]
        reminders = [
            ReminderRead(
                id=row.reminder.id,
                tone=ReminderTone(row.reminder.tone),
                tone_label=copy.REMINDER_TONE_LABELS[row.reminder.tone],
                days_overdue=row.reminder.days_overdue,
                drafted_on=row.reminder.drafted_on,
                approval_id=row.reminder.approval_id,
                approval_status=row.approval_status,
            )
            for row in await self._r.reminders.for_invoice(invoice.id)
        ]
        pattern = (await self.patterns([invoice.customer_id]))[invoice.customer_id]
        booked = realised = None
        if self._visible:
            base_currency = tenant.base_currency if tenant is not None else invoice.currency
            calc = RealisedFxCalculator(self._r.realised_fx, self._r.fx_rates)
            rate = await calc.invoice_rate(invoice, base_currency)
            booked = rate_used(rate) if rate is not None else None
            realised = await calc.detail(base_currency, FxFilters(invoice_id=invoice.id))
        declaration_lock = await self._declaration_lock(invoice)
        return InvoiceDetail(
            **base.model_dump(),
            allocations=allocations,
            reminders=reminders,
            payment_pattern=pattern_read(pattern),
            expected_payment_date=expected_payment_date(invoice.due_date, pattern)
            if is_open(invoice)
            else None,
            reversed_allocations=reversed_,
            adjustments=adjustments,
            booked_rate=booked,
            realised_fx=realised,
            declaration_lock=declaration_lock,
        )

    async def _declaration_lock(self, invoice: Invoice) -> DeclarationLockRead | None:
        """#650: the filed export declaration that locks a draft or issued export commercial
        invoice (ADR 0102 "Declaration lock")."""
        from app.services.declaration_lock import lock_for_invoice

        if invoice.status == InvoiceStatus.CANCELLED.value:
            return None
        lock = await lock_for_invoice(self._r.invoices.db, invoice)
        if lock is None:
            return None
        return DeclarationLockRead(
            declaration_id=lock.declaration_id,
            number=lock.number,
            type_code=lock.type_code,
            status=CustomsDeclarationStatus(lock.status),
            href=f"/shipments/{lock.shipment_id}/customs",
        )

    def _filters(
        self,
        *,
        statuses: Sequence[InvoiceStatus] | None,
        bucket: AgeingBucket | None,
        customer_id: uuid.UUID | None,
        shipment_id: uuid.UUID | None,
        q: str | None,
        today: date,
    ) -> InvoiceFilters:
        due_from = due_to = None
        if bucket is not None:
            due_from, due_to = due_date_range(bucket, today)
        return InvoiceFilters(
            statuses=tuple(s.value for s in statuses) if statuses else None,
            customer_id=customer_id,
            shipment_id=shipment_id,
            due_from=due_from,
            due_to=due_to,
            q=q,
        )

    async def list(
        self,
        *,
        statuses: Sequence[InvoiceStatus] | None,
        bucket: AgeingBucket | None,
        customer_id: uuid.UUID | None,
        shipment_id: uuid.UUID | None,
        q: str | None,
        cursor: str | None,
        limit: int | None,
    ) -> Page[InvoiceRead]:
        today = tenant_today(await self._tenant())
        f = self._filters(
            statuses=statuses,
            bucket=bucket,
            customer_id=customer_id,
            shipment_id=shipment_id,
            q=q,
            today=today,
        )
        rows, next_cursor = await self._r.invoices.search(f, cursor=cursor, limit=limit)
        names = await self._r.invoices.party_names(list({r.customer_id for r in rows}))
        return Page(
            items=[
                invoice_read(
                    r, customer_name=names.get(r.customer_id), today=today, visible=self._visible
                )
                for r in rows
            ],
            next_cursor=next_cursor,
        )

    async def board(
        self,
        *,
        group_by: InvoiceGroupBy,
        statuses: Sequence[InvoiceStatus] | None,
        bucket: AgeingBucket | None,
        customer_id: uuid.UUID | None,
        q: str | None,
        show_empty: bool,
        per_group: int,
    ) -> InvoiceBoard:
        today = tenant_today(await self._tenant())
        # Ageing is about what is still owed: the bucket board shows open invoices only.
        if group_by is InvoiceGroupBy.BUCKET and not statuses:
            statuses = [InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID]
        f = self._filters(
            statuses=statuses,
            bucket=bucket,
            customer_id=customer_id,
            shipment_id=None,
            q=q,
            today=today,
        )
        stats = await self._r.invoices.group_stats(f, group_by, today)
        heads = await self._r.invoices.group_heads(f, group_by, today, per_group)
        counts: dict[str, int] = defaultdict(int)
        totals: dict[str, list[CurrencyAmount]] = defaultdict(list)
        for st in stats:
            key = st.key or ""
            counts[key] += st.count
            if self._visible:
                totals[key].append(
                    CurrencyAmount(currency=st.currency, amount=st.outstanding, count=st.count)
                )
        rows: dict[str, list[Invoice]] = defaultdict(list)
        more: set[str] = set()
        for invoice, key, rn in heads:
            if rn > per_group:
                more.add(key)
            else:
                rows[key].append(invoice)
        customer_ids = list({i.customer_id for group in rows.values() for i in group})
        if group_by is InvoiceGroupBy.CUSTOMER:
            keys = sorted(counts, key=lambda k: (-counts[k], k))
            customer_ids = list({*customer_ids, *(uuid.UUID(k) for k in keys if k)})
        else:
            keys = [b.value for b in BUCKET_ORDER if show_empty or b.value in counts]
        names = await self._r.invoices.party_names(customer_ids)
        patterns: dict[uuid.UUID, PaymentPattern] = (
            await self.patterns([uuid.UUID(k) for k in keys])
            if group_by is InvoiceGroupBy.CUSTOMER
            else {}
        )
        groups = []
        for key in keys:
            items = [
                invoice_read(
                    i, customer_name=names.get(i.customer_id), today=today, visible=self._visible
                )
                for i in rows.get(key, [])
            ]
            if group_by is InvoiceGroupBy.CUSTOMER:
                cid = uuid.UUID(key)
                label = names.get(cid, key)
                pattern: PatternRead | None = pattern_read(patterns[cid])
            else:
                label, pattern = copy.BUCKET_LABELS[key], None
            groups.append(
                InvoiceGroup(
                    key=key,
                    label=label,
                    count=counts.get(key, 0),
                    totals=sorted(totals.get(key, []), key=lambda t: t.currency),
                    items=items,
                    # Continue on the plain list with this group's filter.
                    next_cursor=_continue(rows[key]) if key in more else None,
                    payment_pattern=pattern,
                )
            )
        return InvoiceBoard(group_by=group_by.value, groups=groups)

    # ================================================================ patterns and summary

    async def patterns(self, customer_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, PaymentPattern]:
        history: dict[uuid.UUID, builtins.list[Settled]] = defaultdict(list)
        for row in await self._r.invoices.settled_history(
            list(customer_ids), per_customer=PATTERN_WINDOW
        ):
            history[row.customer_id].append(Settled(row.due_date, row.settled_on))
        return {cid: payment_pattern(history.get(cid, [])) for cid in customer_ids}

    async def open_snapshot(
        self, *, customer_id: uuid.UUID | None, overdue_only: bool, limit: int
    ) -> tuple[InvoiceTotals, builtins.list[InvoiceRead]]:
        """Full totals and the earliest open invoices with identical buyer and date filters."""
        today = tenant_today(await self._tenant())
        filters = InvoiceFilters(
            customer_id=customer_id,
            due_to=today - timedelta(days=1) if overdue_only else None,
        )
        totals = await self._invoice_totals(today, filters)
        rows = await self._r.invoices.earliest_open(filters, limit)
        names = await self._r.invoices.party_names(list({r.customer_id for r in rows}))
        return totals, [
            invoice_read(
                r, customer_name=names.get(r.customer_id), today=today, visible=self._visible
            )
            for r in rows
        ]

    async def _invoice_totals(self, today: date, filters: InvoiceFilters) -> InvoiceTotals:
        visible = self._visible
        ageing = await self._r.invoices.ageing(today, filters)
        order = {b.value: n for n, b in enumerate(BUCKET_ORDER)}
        ageing.sort(key=lambda r: (order[r.bucket], r.currency))

        def amount(value: Decimal) -> Decimal | None:
            return value if visible else None

        in_motion: dict[str, tuple[Decimal, int]] = {}
        overdue: dict[str, tuple[Decimal, int]] = {}
        for row in ageing:
            total, count = in_motion.get(row.currency, (Decimal(0), 0))
            in_motion[row.currency] = (total + row.outstanding, count + row.count)
            if row.bucket != AgeingBucket.CURRENT.value:
                total, count = overdue.get(row.currency, (Decimal(0), 0))
                overdue[row.currency] = (total + row.outstanding, count + row.count)

        def amounts(sums: dict[str, tuple[Decimal, int]]) -> builtins.list[CurrencyAmount]:
            return [
                CurrencyAmount(currency=c, amount=amount(v), count=n)
                for c, (v, n) in sorted(sums.items())
            ]

        return InvoiceTotals(
            money_in_motion=amounts(in_motion),
            overdue=amounts(overdue),
            ageing=[
                BucketTotal(
                    bucket=AgeingBucket(r.bucket),
                    label=copy.BUCKET_LABELS[r.bucket],
                    currency=r.currency,
                    amount=amount(r.outstanding),
                    count=r.count,
                )
                for r in ageing
            ],
        )

    async def summary(self) -> PaymentsSummary:
        totals = await self._invoice_totals(tenant_today(await self._tenant()), InvoiceFilters())
        visible = self._visible
        unallocated = await self._r.payments.unallocated_totals() if visible else []
        held = await self._r.advances.held_totals() if visible else []
        incentives = await self._r.incentives.due_totals()
        return PaymentsSummary(
            amounts_visible=visible,
            money_in_motion=totals.money_in_motion,
            overdue=totals.overdue,
            ageing=totals.ageing,
            unallocated_payments=[
                CurrencyAmount(currency=t.currency, amount=t.amount, count=t.count)
                for t in unallocated
            ],
            incentives_due=[
                CurrencyAmount(
                    currency=t.currency, amount=t.amount if visible else None, count=t.count
                )
                for t in incentives
            ],
            incentives_blocked=await self._r.incentives.blocked_count(),
            realisation_open=await self._r.realisation.open_count(),
            reminders_waiting=await self._r.reminders.waiting_count(),
            advances_held=[
                CurrencyAmount(currency=h.currency, amount=h.remaining, count=h.count) for h in held
            ],
        )


def _continue(rows: Sequence[Invoice]) -> str | None:
    if not rows:
        return None
    last = rows[-1]
    return encode_cursor((last.created_at, last.id))
