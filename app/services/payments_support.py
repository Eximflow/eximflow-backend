"""Shared helpers for the payments services: tenant dates, pack lookup, settings, read builders.

Read builders apply amount visibility once (ADR 0044): without `finance:read` the API returns
statuses, dates and ageing but null amounts and `amounts_visible: false`.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from app.core import channel_hold, copy
from app.core.constants import Channel
from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.payment_constants import (
    OPEN_INVOICE_STATUSES,
    SETTLED_INVOICE_STATUSES,
    AllocationMethod,
    InvoiceKind,
    InvoiceNoteKind,
    InvoiceNoteStatus,
    InvoiceStatus,
    PaymentSource,
    PaymentStatus,
    TimerKind,
)
from app.core.tenancy import TenantContext
from app.models.party import Contact
from app.models.payments import (
    Invoice,
    InvoiceNote,
    PaymentAllocation,
    PaymentReceived,
    PaymentSettings,
)
from app.models.tenant import Tenant
from app.packs.base import CountryPack
from app.packs.registry import get_pack
from app.repositories.payments import (
    InvoiceRepository,
    PaymentLookups,
    PaymentSettingsRepository,
)
from app.schemas.payments import (
    AllocationRead,
    InvoiceNoteRead,
    InvoiceRead,
    PatternRead,
    PaymentRead,
    PaymentSettingsRead,
)
from app.services.payments.ageing import bucket_for, days_overdue
from app.services.payments.balance import Balance
from app.services.payments.matching import DEFAULT_CHARGES_CAPS, MatchSettings
from app.services.payments.patterns import PatternKind, PaymentPattern
from app.services.payments.reminders import TIMER_OFFSETS
from app.services.shipments.coordinator import ShipmentCoordinator
from app.services.shipments.proposals import RiskSignalsUpdated, TracksRefreshRequested
from app.services.tenant_time import tenant_today as tenant_today
from app.services.tenant_time import tenant_zone as tenant_zone

log = get_logger("payments")

INVOICE = "invoice"
PAYMENT = "payment"
REALISATION = "realisation_record"
INCENTIVE = "incentive_claim"
REMINDER_HOUR = 9  # collection timers fire at 09:00 in the tenant's time zone


def local_morning(tenant: Tenant | None, day: date) -> datetime:
    """09:00 on `day` in the tenant's zone, as UTC."""
    return datetime.combine(day, time(REMINDER_HOUR), tzinfo=tenant_zone(tenant)).astimezone(UTC)


def pack_for(tenant: Tenant | None) -> CountryPack:
    """The tenant's own jurisdiction decides realisation and incentives (ADR 0045)."""
    return get_pack(tenant.country if tenant is not None else None)


def payment_dedupe_key(
    *,
    bank_reference: str | None,
    amount: Decimal,
    currency: str,
    value_date: date,
    fallback: str | None = None,
) -> str | None:
    """Same bank line twice → same key. Without a bank reference only statement lines (which
    pass their text as `fallback`) are keyed; manual entries without one never collide."""
    basis = bank_reference.strip().upper() if bank_reference else fallback
    if not basis:
        return None
    raw = f"{basis}|{amount.normalize():f}|{currency}|{value_date.isoformat()}"
    return "pay:" + hashlib.sha256(raw.encode()).hexdigest()[:40]


async def current_settings(
    ctx: TenantContext, repo: PaymentSettingsRepository, *, lock: bool = False
) -> PaymentSettings:
    found = await repo.current(lock=lock)
    if found is not None:
        return found
    return await repo.add(PaymentSettings(tenant_id=ctx.tenant_id))


def match_settings(row: PaymentSettings) -> MatchSettings:
    caps = (
        {k: Decimal(v) for k, v in row.charges_caps.items()}
        if row.charges_caps is not None
        else dict(DEFAULT_CHARGES_CAPS)
    )
    return MatchSettings(
        charges_tolerance_pct=row.charges_tolerance_pct, charges_tolerance_abs=caps
    )


def settings_read(row: PaymentSettings) -> PaymentSettingsRead:
    caps = match_settings(row).charges_tolerance_abs
    return PaymentSettingsRead(
        auto_apply_max_amount=row.auto_apply_max_amount,
        auto_apply_currency=row.auto_apply_currency,
        auto_apply_min_confidence=row.auto_apply_min_confidence,
        charges_tolerance_pct=row.charges_tolerance_pct,
        charges_caps=dict(caps),
        reminders_enabled=row.reminders_enabled,
        reminder_min_gap_days=row.reminder_min_gap_days,
        version=row.version,
    )


def is_open(invoice: Invoice) -> bool:
    return InvoiceStatus(invoice.status) in OPEN_INVOICE_STATUSES


def balance_of(invoice: Invoice) -> Balance:
    return Balance(
        total=invoice.total_amount,
        debited=invoice.debited_amount,
        credited=invoice.credited_amount,
        settled=invoice.settled_amount,
    )


def rebalance(invoice: Invoice) -> InvoiceStatus:
    """Recompute the outstanding amount and, for an issued invoice, its status (ADR 0102).
    Returns the status before."""
    before = InvoiceStatus(invoice.status)
    balance = balance_of(invoice)
    invoice.outstanding_amount = balance.outstanding
    if before not in (InvoiceStatus.DRAFT, InvoiceStatus.CANCELLED):
        invoice.status = balance.status().value
    return before


async def schedule_collection(
    ctx: TenantContext,
    lookups: PaymentLookups,
    invoice: Invoice,
    tenant: Tenant | None,
    *,
    rearm: bool = False,
) -> None:
    """One timer per reminder step (ADR 0044); steps already past are skipped. `rearm` brings
    back the steps cancelled when the invoice was settled (it reopened)."""
    now_utc = local_morning(tenant, tenant_today(tenant))
    for offset in TIMER_OFFSETS:
        due_at = local_morning(tenant, invoice.due_date + timedelta(days=offset))
        if due_at < now_utc:
            continue
        await lookups.timers.schedule(
            tenant_id=ctx.tenant_id,
            kind=TimerKind.INVOICE_COLLECTION.value,
            subject_type=INVOICE,
            subject_id=invoice.id,
            due_at=due_at,
            payload={"offset_days": offset},
            dedupe_key=f"invoice:{invoice.id}:collection:{offset}",
            rearm=rearm,
        )


async def settlement_changed(
    ctx: TenantContext,
    lookups: PaymentLookups,
    invoice: Invoice,
    before: InvoiceStatus,
    *,
    settled_on: date | None,
    tenant: Tenant | None,
) -> None:
    """Follow-ups when an invoice becomes settled or reopens: collection timers, `settled_on`
    (for the buyer's payment pattern) and the domain event."""
    after = InvoiceStatus(invoice.status)
    was, now = before in SETTLED_INVOICE_STATUSES, after in SETTLED_INVOICE_STATUSES
    if now and not was:
        invoice.settled_on = settled_on if after is InvoiceStatus.PAID else None
        await lookups.timers.cancel_for_subject(INVOICE, invoice.id)
        event = "invoice.paid" if after is InvoiceStatus.PAID else "invoice.credited"
    elif was and not now:
        invoice.settled_on = None
        await schedule_collection(ctx, lookups, invoice, tenant, rearm=True)
        event = "invoice.reopened"
    else:
        return
    await lookups.events.append(
        ctx,
        type=event,
        subject_type=INVOICE,
        subject_id=invoice.id,
        payload={"ref": invoice.ref, "label": copy.PAYMENT_EVENTS[event]},
    )


def invoice_read(
    invoice: Invoice, *, customer_name: str | None, today: date, visible: bool
) -> InvoiceRead:
    open_ = is_open(invoice)
    bucket = bucket_for(invoice.due_date, today) if open_ else None
    return InvoiceRead(
        id=invoice.id,
        ref=invoice.ref,
        kind=InvoiceKind(invoice.kind),
        status=InvoiceStatus(invoice.status),
        status_label=copy.INVOICE_STATUS_LABELS[invoice.status],
        trade_direction=invoice.trade_direction,
        sales_order_id=invoice.sales_order_id,
        shipment_id=invoice.shipment_id,
        customer_id=invoice.customer_id,
        customer_name=customer_name,
        pi_number=invoice.pi_number,
        buyer_reference=invoice.buyer_reference,
        currency=invoice.currency,
        issue_date=invoice.issue_date,
        due_date=invoice.due_date,
        payment_terms_days=invoice.payment_terms_days,
        days_overdue=max(days_overdue(invoice.due_date, today), 0) if open_ else 0,
        bucket=bucket,
        bucket_label=copy.BUCKET_LABELS[bucket.value] if bucket else None,
        amounts_visible=visible,
        total_amount=invoice.total_amount if visible else None,
        settled_amount=invoice.settled_amount if visible else None,
        outstanding_amount=invoice.outstanding_amount if visible else None,
        settled_on=invoice.settled_on,
        created_at=invoice.created_at,
        version=invoice.version,
        credited_amount=invoice.credited_amount if visible else None,
        debited_amount=invoice.debited_amount if visible else None,
        adjusted_total=balance_of(invoice).adjusted if visible else None,
        finalized_at=invoice.finalized_at,
        cancel_reason=invoice.cancel_reason,
        # --- #53 invoice tax treatment and e-invoice reference (ADR 0281)
        tax_treatment_code=invoice.tax_treatment_code,
        tax_treatment=invoice.tax_treatment or None,  # validated into TaxTreatmentSnapshot
        e_invoice_scheme=invoice.e_invoice_scheme,
        e_invoice_reference=invoice.e_invoice_reference,
        e_invoice_qr=invoice.e_invoice_qr,
        e_invoice_recorded_at=invoice.e_invoice_recorded_at,
    )


def note_read(n: InvoiceNote) -> InvoiceNoteRead:
    return InvoiceNoteRead(
        id=n.id,
        invoice_id=n.invoice_id,
        kind=InvoiceNoteKind(n.kind),
        kind_label=copy.INVOICE_NOTE_KIND_LABELS[n.kind],
        ref=n.ref,
        status=InvoiceNoteStatus(n.status),
        status_label=copy.INVOICE_NOTE_STATUS_LABELS[n.status],
        note_date=n.note_date,
        currency=n.currency,
        amount=n.amount,
        tax_amount=n.tax_amount,
        reason=n.reason,
        cancel_reason=n.cancel_reason,
        cancelled_at=n.cancelled_at,
        created_at=n.created_at,
        version=n.version,
    )


def payment_read(p: PaymentReceived) -> PaymentRead:
    return PaymentRead(
        id=p.id,
        amount=p.amount,
        currency=p.currency,
        value_date=p.value_date,
        payer_party_id=p.payer_party_id,
        payer_name=p.payer_name,
        remitter_text=p.remitter_text,
        bank_reference=p.bank_reference,
        bank_charges=p.bank_charges,
        converted_amount=p.converted_amount,
        converted_currency=p.converted_currency,
        fx_rate=p.fx_rate,
        fx_rate_date=p.fx_rate_date,
        source=PaymentSource(p.source),
        source_document_id=p.source_document_id,
        allocated_amount=p.allocated_amount,
        unallocated_amount=p.amount - p.allocated_amount,
        status=PaymentStatus(p.status),
        status_label=copy.PAYMENT_STATUS_LABELS[p.status],
        created_at=p.created_at,
        version=p.version,
        bank_account_id=p.bank_account_id,
    )


def allocation_read(
    a: PaymentAllocation,
    *,
    payment_currency: str,
    invoices: Mapping[uuid.UUID, tuple[str | None, str]],
) -> AllocationRead:
    ref, currency = invoices.get(a.invoice_id, (None, None))
    return AllocationRead(
        id=a.id,
        payment_id=a.payment_id,
        invoice_id=a.invoice_id,
        invoice_ref=ref,
        currency=payment_currency,
        amount=a.amount,
        invoice_currency=currency,
        invoice_amount=a.invoice_amount,
        bank_charges=a.bank_charges,
        fx_rate=a.fx_rate,
        fx_rate_date=a.fx_rate_date,
        method=AllocationMethod(a.method),
        confidence=a.confidence,
        created_at=a.created_at,
        reversed_at=a.reversed_at,
        reversed_by=a.reversed_by,
        reversal_reason=a.reversal_reason,
        advance_id=a.advance_id,
    )


def pattern_read(p: PaymentPattern) -> PatternRead:
    label = copy.PATTERN_LABELS[p.kind.value]
    if p.kind in (PatternKind.LATE, PatternKind.EARLY):
        label = label.format(days=abs(p.typical_days))
    return PatternRead(
        kind=p.kind.value,
        label=label,
        sample_size=p.sample_size,
        average_days_late=p.average_days_late,
        on_time_share=p.on_time_share,
    )


def message_contact(contacts: Sequence[Contact]) -> tuple[Contact, Channel] | None:
    """The contact a message goes to (primary first) and the channel they can be reached on."""
    for contact in contacts:
        whatsapp = contact.whatsapp if not channel_hold.blocked(Channel.WHATSAPP) else None
        prefers_whatsapp = contact.preferred_channel == Channel.WHATSAPP.value
        if prefers_whatsapp and whatsapp:
            return contact, Channel.WHATSAPP
        if contact.email:
            return contact, Channel.EMAIL
        if whatsapp:
            return contact, Channel.WHATSAPP
    return None


def add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    for d in (day.day, 30, 29, 28):
        try:
            return date(year, month, d)
        except ValueError:
            continue
    raise AssertionError("unreachable")  # pragma: no cover


class ShipmentSignals:
    """Tells the shipment coordinator what the payments module recorded (ADR 0002: the
    coordinator is the only writer of shipment state): whether an invoice is overdue (risk), and
    that invoices, payments, realisation or incentive claims changed, so it derives the money and
    regulatory tracks (ADR 0071). A closed or deleted shipment is skipped."""

    def __init__(
        self, coordinator: ShipmentCoordinator | None, invoices: InvoiceRepository
    ) -> None:
        self._coordinator = coordinator
        self._invoices = invoices

    async def refresh(self, shipment_id: uuid.UUID | None, today: date) -> None:
        if self._coordinator is None or shipment_id is None:
            return
        overdue = await self._invoices.overdue_count_for_shipment(shipment_id, today) > 0
        try:
            await self._coordinator.apply(shipment_id, RiskSignalsUpdated(payment_overdue=overdue))
        except (NotFoundError, ConflictError):
            log.info("payment_signal_skipped", shipment_id=str(shipment_id))
            return
        await self.tracks(shipment_id)

    async def tracks(self, shipment_id: uuid.UUID | None) -> None:
        """Invoices, payments, realisation or incentive claims of the shipment changed."""
        if self._coordinator is None or shipment_id is None:
            return
        try:
            await self._coordinator.apply(shipment_id, TracksRefreshRequested())
        except (NotFoundError, ConflictError):
            log.info("tracks_signal_skipped", shipment_id=str(shipment_id))
