"""Timer handlers by kind (ADR 0022). The dispatcher claims due timers and calls the handler
registered for each timer's kind inside the tenant's transaction.

A handler must be idempotent: a timer can be delivered again after a crash between the handler's
work and the commit (at-least-once).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.core.ai_features import AIFeature, AIMode
from app.core.compose_constants import FollowUpTimer
from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.payment_constants import TimerKind as PaymentTimerKind
from app.core.shadow import ShadowJob
from app.core.shipment_constants import CutoffKind, TimerKind
from app.core.tenancy import TenantContext
from app.core.tracking_constants import TrackingTimerKind
from app.repositories.ai_feature import AIFeatureSettingRepository
from app.repositories.company import PaymentTermRepository
from app.repositories.identity import TenantRepository
from app.repositories.memory import MemoryItemRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.orders import (
    OrderLookupRepository,
    PurchaseOrderLineRepository,
    PurchaseOrderRepository,
    QuotationLineRepository,
    QuotationRepository,
    RequirementLineRepository,
    RequirementRepository,
    SalesOrderLineRepository,
    SalesOrderRepository,
)
from app.repositories.unit_of_work import UnitOfWork
from app.services.ai_feature_service import feature_enabled, feature_mode
from app.services.approval_service import EXPIRY_TIMER, ApprovalService, ApprovalSettings
from app.services.collections_service import CollectionsService
from app.services.exception_planner_service import ExceptionPlannerService
from app.services.follow_up_service import FollowUpService, FollowUpServiceSettings
from app.services.followups.memory import ConfirmedMemoryFacts
from app.services.numbering_service import NumberingService
from app.services.order_support import QUOTATION_EXPIRE_TIMER, OrderRepositories
from app.services.payments_support import ShipmentSignals
from app.services.quotation_service import QuotationService
from app.services.recovery_wording import TemplateRecoveryWriter
from app.services.shadow.dry_runs import follow_up_enricher, run_dry
from app.services.shipments.coordinator import ShipmentCoordinator
from app.services.shipments.proposals import CutoffReminderDue
from app.services.tracking_service import TrackingService

log = get_logger("timers")


@dataclass(frozen=True)
class TimerJob:
    """What a handler gets: a copy of the timer row, never the row itself."""

    id: uuid.UUID
    kind: str
    subject_type: str
    subject_id: uuid.UUID
    due_at: datetime
    payload: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str | None = None
    # Failed runs so far (ADR 0042).
    attempts: int = 0


TimerHandler = Callable[[TenantContext, UnitOfWork, TimerJob], Awaitable[None]]


class TimerHandlerRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, TimerHandler] = {}

    def register(self, kind: str, handler: TimerHandler) -> None:
        if kind in self._handlers:
            raise ValueError(f"a handler for {kind!r} is already registered")
        self._handlers[kind] = handler

    def get(self, kind: str) -> TimerHandler | None:
        return self._handlers.get(kind)

    def kinds(self) -> frozenset[str]:
        return frozenset(self._handlers)


async def _on(uow: UnitOfWork, feature: AIFeature) -> bool:
    """Is this AI feature on for the timer's workspace (ADR 0080)? Read in the timer's own
    transaction; automations whose feature is off never propose."""
    return await feature_enabled(uow.repo(AIFeatureSettingRepository), feature)


async def _mode(uow: UnitOfWork, feature: AIFeature) -> AIMode:
    """`off`, `shadow` or `on` for the timer's workspace (ADR 0212)."""
    return await feature_mode(uow.repo(AIFeatureSettingRepository), feature)


async def follow_ups_in_shadow(
    ctx: TenantContext,
    uow: UnitOfWork,
    work: Callable[[FollowUpService], Awaitable[object]],
) -> int:
    """Follow-ups in shadow mode (ADR 0212): the real chase runs in a dry run; the reminders it
    would have proposed become shadow runs and everything else it wrote is rolled back."""

    async def chase(approvals: ApprovalService) -> None:
        await work(follow_up_service(ctx, uow, approvals))

    refs = await run_dry(
        ctx,
        uow.timers.db,
        ShadowJob.FOLLOW_UPS,
        chase,
        enrich=follow_up_enricher(uow.follow_ups),
    )
    return len(refs)


async def handle_cutoff_reminder(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Ask the coordinator to create the reminder task (it drops stale reminders)."""
    if job.dedupe_key is None:  # pragma: no cover - the coordinator always sets one
        log.warning("cutoff_reminder_without_key", timer_id=str(job.id))
        return
    proposal = CutoffReminderDue(
        booking_id=uuid.UUID(str(job.payload["booking_id"])),
        cutoff=CutoffKind(job.payload["cutoff"]),
        cutoff_at=datetime.fromisoformat(str(job.payload["cutoff_at"])),
        hours_before=int(job.payload["hours_before"]),
        dedupe_key=job.dedupe_key,
    )
    try:
        await ShipmentCoordinator(ctx, uow.shipments).apply(job.subject_id, proposal)
    except NotFoundError:
        log.info("cutoff_reminder_shipment_gone", timer_id=str(job.id))
        return
    # Follow-ups (ADR 0054): chase the forwarder about this cut-off, and look for required
    # documents nobody has sent yet. Idempotent: one follow-up per cut-off, one step per reminder.
    # Turned off (ADR 0080): the reminder task above is all; people chase by hand. In shadow
    # (ADR 0212) the chase is a dry run: measured, never proposed.
    mode = await _mode(uow, AIFeature.FOLLOW_UPS)
    if mode is AIMode.OFF:
        return

    async def chase(follow_ups: FollowUpService) -> None:
        await follow_ups.on_cutoff_reminder(
            job.subject_id,
            booking_id=proposal.booking_id,
            cutoff=proposal.cutoff,
            cutoff_at=proposal.cutoff_at,
        )
        await follow_ups.scan_missing_documents(job.subject_id)

    if mode is AIMode.SHADOW:
        await follow_ups_in_shadow(ctx, uow, chase)
        await follow_up_service(ctx, uow).schedule_next_scan(job.subject_id)
        return
    await chase(follow_up_service(ctx, uow))


def follow_up_service(
    ctx: TenantContext, uow: UnitOfWork, approvals: ApprovalService | None = None
) -> FollowUpService:
    return FollowUpService(
        ctx,
        uow.follow_ups,
        approvals or ApprovalService(ctx, uow.approvals, settings=ApprovalSettings.from_config()),
        memory=ConfirmedMemoryFacts(uow.repo(MemoryItemRepository)),
        settings=FollowUpServiceSettings.from_config(),
    )


async def handle_follow_up_step(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """A follow-up's next step (or its snooze, or its quiet hours) is due. Nothing is proposed
    unless Follow-ups is on (the follow-up waits; a person can stop it). In shadow a follow-up
    never has a next step of its own: each item is measured at its first reminder."""
    if not await _on(uow, AIFeature.FOLLOW_UPS):
        log.info("follow_up_step_skipped_ai_off", follow_up_id=str(job.subject_id))
        return
    await follow_up_service(ctx, uow).run_step(job.subject_id)


async def handle_missing_documents(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Daily look for required documents a third party still owes (subject: the shipment)."""
    mode = await _mode(uow, AIFeature.FOLLOW_UPS)
    if mode is AIMode.OFF:
        return
    if mode is AIMode.SHADOW:

        async def scan(follow_ups: FollowUpService) -> None:
            await follow_ups.scan_missing_documents(job.subject_id)

        await follow_ups_in_shadow(ctx, uow, scan)
        await follow_up_service(ctx, uow).schedule_next_scan(job.subject_id)
        return
    await follow_up_service(ctx, uow).scan_missing_documents(job.subject_id)


async def handle_approval_expiry(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """An approval nobody decided in time (ADR 0026 §11). Idempotent: only a pending approval
    past its `expires_at` changes."""
    await ApprovalService(ctx, uow.approvals).expire(job.subject_id)


async def handle_quotation_expiry(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """A sent quotation whose validity ended (ADR 0024 §7). Idempotent: anything but a sent,
    out-of-date quotation is left alone."""
    tenant = await uow.repo(TenantRepository).get(ctx.tenant_id)
    numbering = NumberingService(
        ctx,
        uow.repo(NumberingRepository),
        uow.audit,
        fiscal_year_start_month=tenant.fiscal_year_start_month if tenant else 1,
    )
    try:
        service = QuotationService(ctx, order_repositories(uow), numbering, costs_visible=False)
        await service.expire(job.subject_id)
    except NotFoundError:
        log.info("quotation_expiry_gone", timer_id=str(job.id))


def order_repositories(uow: UnitOfWork) -> OrderRepositories:
    return OrderRepositories(
        requirements=uow.repo(RequirementRepository),
        requirement_lines=uow.repo(RequirementLineRepository),
        quotations=uow.repo(QuotationRepository),
        quotation_lines=uow.repo(QuotationLineRepository),
        sales_orders=uow.repo(SalesOrderRepository),
        sales_order_lines=uow.repo(SalesOrderLineRepository),
        purchase_orders=uow.repo(PurchaseOrderRepository),
        purchase_order_lines=uow.repo(PurchaseOrderLineRepository),
        lookups=uow.repo(OrderLookupRepository),
        tenants=uow.repo(TenantRepository),
        audit=uow.audit,
        events=uow.events,
        timers=uow.timers,
        payment_terms=uow.repo(PaymentTermRepository),
    )


async def handle_invoice_collection(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """An invoice reached a collection step (ADR 0044): flag the shipment overdue and draft the
    next reminder into Approvals. Idempotent: the reminder proposal is deduped per step."""
    config = get_settings()
    approvals = ApprovalService(
        ctx,
        uow.approvals,
        settings=ApprovalSettings(
            undo_window=timedelta(seconds=config.outbox_undo_window_s),
            raise_after=config.approvals_raise_after,
            app_link_domains=frozenset(d.lower() for d in config.app_link_domains),
        ),
    )
    signals = ShipmentSignals(ShipmentCoordinator(ctx, uow.shipments), uow.payments.invoices)
    service = CollectionsService(ctx, uow.payments, uow.payment_lookups, approvals, signals)
    # Collections off (ADR 0080): the invoice is still flagged overdue; no reminder is drafted.
    remind = await _on(uow, AIFeature.COLLECTIONS)
    # --- #82 collections desk: an active Collections desk case on the invoice proposes the
    # reminders itself (ADR 0456 "Collections desk (#82)"); the legacy timer only flags.
    if remind and await _collections_desk_owns(uow, job.subject_id):
        remind = False
    # --- end #82
    await service.on_collection_timer(job.subject_id, remind=remind)


# --- #82 collections desk
async def _collections_desk_owns(uow: UnitOfWork, invoice_id: uuid.UUID) -> bool:
    """The Collections desk is on and has an active case on this invoice."""
    from app.core.desk_constants import DeskCaseStatus, DeskKey
    from app.repositories.desk import DeskCaseRepository

    if not await _on(uow, AIFeature.COLLECTIONS_DESK):
        return False
    case = await uow.repo(DeskCaseRepository).for_record(
        DeskKey.COLLECTIONS.value, "invoice", invoice_id
    )
    return case is not None and case.status == DeskCaseStatus.ACTIVE.value


# --- end #82


async def handle_free_time(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Free time at destination is about to end (or ended): task + alert, unless the plan moved
    on (container picked up, new last free day) and this timer is stale (ADR 0056)."""
    if job.dedupe_key is None:  # pragma: no cover - always planned with a key
        return
    if not await _on(uow, AIFeature.LIVE_TRACKING):
        return
    unit = uow.tracking
    service = TrackingService(ctx, unit.tracking, unit.shipments)
    await service.free_time_due(job.subject_id, dedupe_key=job.dedupe_key)


async def handle_exception_follow_up(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Check back on a chosen recovery option (ADR 0057)."""
    if job.dedupe_key is None or "exception_id" not in job.payload:  # pragma: no cover
        return
    if not await _on(uow, AIFeature.LIVE_TRACKING):
        return
    unit = uow.tracking
    planner = ExceptionPlannerService(
        ctx,
        unit,
        approvals=ApprovalService(ctx, unit.approvals),
        writer=TemplateRecoveryWriter(),
    )
    await planner.follow_up_due(
        job.subject_id,
        exception_id=uuid.UUID(str(job.payload["exception_id"])),
        key=job.dedupe_key,
    )


async def handle_data_rights(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """Workspace deletion, retention purge and export expiry run as tasks (ADR 0068): they touch
    storage and every table, so they don't belong in the timer's transaction."""
    from app.clients.queue.factory import get_task_queue
    from app.core.constants import TaskQueueName
    from app.core.data_rights_constants import DATA_RIGHTS_TASK, TIMER_PHASES

    await get_task_queue().enqueue(
        DATA_RIGHTS_TASK,
        ctx,
        {"request_id": str(job.subject_id), "phase": TIMER_PHASES[job.kind].value},
        queue=TaskQueueName.DEFAULT,
    )


def default_registry() -> TimerHandlerRegistry:
    # Imported here: the Smart inbox handlers import `TimerJob` from this module.
    from app.core.intake_constants import COMMITMENT_CHECK_TIMER, PRODUCT_INDEX_TIMER
    from app.services.intake_timers import make_commitment_check, make_product_index

    registry = TimerHandlerRegistry()
    registry.register(TimerKind.CUTOFF_REMINDER.value, handle_cutoff_reminder)
    registry.register(EXPIRY_TIMER, handle_approval_expiry)
    registry.register(QUOTATION_EXPIRE_TIMER, handle_quotation_expiry)
    registry.register(PaymentTimerKind.INVOICE_COLLECTION.value, handle_invoice_collection)
    registry.register(COMMITMENT_CHECK_TIMER, make_commitment_check())
    registry.register(PRODUCT_INDEX_TIMER, make_product_index())
    registry.register(FollowUpTimer.STEP.value, handle_follow_up_step)
    registry.register(FollowUpTimer.COMMITMENT_DUE.value, handle_follow_up_step)
    registry.register(FollowUpTimer.MISSING_DOCUMENTS.value, handle_missing_documents)
    registry.register(TrackingTimerKind.FREE_TIME.value, handle_free_time)
    registry.register(TrackingTimerKind.EXCEPTION_FOLLOW_UP.value, handle_exception_follow_up)
    from app.core.data_rights_constants import DataRightsTimer

    for kind in DataRightsTimer:
        registry.register(kind.value, handle_data_rights)
    # Company registrations about to lapse (ADR 0078).
    from app.core.access_constants import REGISTRATION_EXPIRY_TIMER
    from app.services.registration_timers import handle_registration_expiry

    registry.register(REGISTRATION_EXPIRY_TIMER, handle_registration_expiry)
    # KYC files of parties about to lapse (ADR 0131).
    from app.core.masters_constants import KYC_EXPIRY_TIMER
    from app.services.kyc_timers import handle_kyc_expiry

    registry.register(KYC_EXPIRY_TIMER, handle_kyc_expiry)
    from app.services.record_timers import register_record_timers

    register_record_timers(registry)
    # Bills accepted by the bank reaching maturity (ADR 0100).
    from app.services.bank_timers import register_bank_timers

    register_bank_timers(registry)
    # Re-screening parties after a sanctions list update (ADR 0235).
    from app.services.screening.timers import register_screening_timers

    register_screening_timers(registry)

    # A desk case's next look (ADR 0211).
    from app.services.desk_timers import register_desk_timers

    register_desk_timers(registry)

    # Asking a buyer for feedback on a dispatched sample (ADR 0137).
    from app.services.sample_timers import register_sample_timers

    register_sample_timers(registry)

    # Lots reaching their expiry date (ADR 0140).
    from app.services.lot_timers import register_lot_timers

    register_lot_timers(registry)

    # Product certificates about to lapse (ADR 0134).
    from app.core.quality_constants import CERTIFICATE_EXPIRY_TIMER
    from app.services.certificate_timers import handle_certificate_expiry

    registry.register(CERTIFICATE_EXPIRY_TIMER, handle_certificate_expiry)

    # Tally sync: a domain event's record reconciled into sync items (ADR 0116).
    from app.services.tally.hooks import register_tally_timers

    register_tally_timers(registry)

    # --- #236 fx contracts: a forward contract past maturity with a balance (ADR 0373).
    from app.services.fx_contract_service import register_fx_contract_timers

    register_fx_contract_timers(registry)

    # --- #315 scrips: reminders before a scrip expires, and its expiry (ADR 0377).
    from app.services.scrip_timers import register_scrip_timers

    register_scrip_timers(registry)

    # --- #318 claims: the owner's reminders before a claim's time bar (ADR 0378).
    from app.services.claim_timers import register_claim_timers

    register_claim_timers(registry)

    # --- #323 accounting sync: a domain event's record reconciled into sync items (ADR 0395).
    from app.services.accounting.hooks import register_accounting_timers

    register_accounting_timers(registry)
    # --- end #323

    # --- #241 bank facilities: a drawdown past its due date becomes overdue.
    from app.services.facility_timers import register_facility_timers

    register_facility_timers(registry)

    # --- #308 cases: the owner's alert when a case passes its response target.
    from app.services.case_timers import register_case_timers

    register_case_timers(registry)

    # --- #325 legalisation: the reminder before a job's needed-by date (ADR 0361).
    from app.services.legalisation_service import register_legalisation_timers

    register_legalisation_timers(registry)
    # --- end #325

    # --- #284 guarantees: deadline alerts before expiry and at the claim period's end, then
    # the guarantee lapses.
    from app.services.guarantee_timers import register_guarantee_timers

    register_guarantee_timers(registry)

    # --- #301 job work: material due back from a job worker (ADR 0414).
    from app.services.job_work_service import register_job_work_timers

    register_job_work_timers(registry)
    # --- end #301

    # --- #589 autonomy digest: the owner's "done for you" summary (ADR 0459 part 2c).
    from app.services.autonomy_digest import register_autonomy_timers

    register_autonomy_timers(registry)
    # --- end #589

    # --- #350 import lc presentations: the reminder before the bank's waiver deadline.
    from app.services.lc_presentation_timers import register_lc_presentation_timers

    register_lc_presentation_timers(registry)
    # --- end #350

    # --- #649 out-of-date documents: recheck issued documents against their source data.
    from app.services.compose_staleness_hooks import register_compose_staleness_timers

    register_compose_staleness_timers(registry)
    # --- end #649

    # --- #306 licence obligations: reminders before a duty-relief licence's dates, and expiry.
    from app.services.licence_timers import register_licence_timers

    register_licence_timers(registry)
    # --- end #306
    # --- #730 inbound parking (ADR 0761): items received while the workspace was on hold.
    from app.services.inbound_parking import register_inbound_parking_timers

    register_inbound_parking_timers(registry)
    # --- end #730
    # --- #281 schedule runs: a report schedule's slot is due (ADR 0393 "Runs").
    from app.services.report_schedule_runner import register_report_schedule_timers

    register_report_schedule_timers(registry)
    # --- end #281
    # --- #124 owner WhatsApp: an alert held for the member's quiet hours is queued at their end.
    from app.services.owner_channel_delivery import register_owner_whatsapp_timers

    register_owner_whatsapp_timers(registry)
    # --- end #124
    # --- #187 billing lifecycle: trial end, period end and past-due grace end (ADR 0435).
    from app.services.billing_timers import register_billing_timers

    register_billing_timers(registry)
    # --- end #187
    # --- #130 daily brief: a member's morning brief on WhatsApp is due (queues the brief task).
    from app.services.daily_brief_service import register_daily_brief_timers

    register_daily_brief_timers(registry)
    # --- end #130
    # --- #169 regulatory watch: a watched page is due, or a batch step is ready to poll.
    from app.services.regwatch.timers import register_regwatch_timers

    register_regwatch_timers(registry)
    # --- end #169
    return registry


registry = default_registry()
