"""Housekeeping beat runs (ADR 0006, 0009, 0042). Independent of Celery, so tests call it directly.

Cell-level (no tenant): create the next months' partitions of every partitioned table, purge
expired idempotency keys and old webhook replay rows (SECURITY DEFINER functions return counts
only), and fan out one tenant sweep per active tenant.

Per tenant, inside its RLS session: refresh shipment risk (time passing moves cut-offs closer;
the coordinator writes only when the risk actually changed) and re-queue documents whose render
task was lost (still `pending` long after upload).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.clients.queue.base import TaskQueue
from app.core.config import get_settings
from app.core.constants import ActorType, TaskQueueName
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.maintenance import MaintenanceRepository, StuckDocumentRepository
from app.repositories.platform_access import ApiKeyRequestRepository, WebhookDeliveryRepository
from app.repositories.unit_of_work import UnitOfWork
from app.services.document_service import RENDER_TASK
from app.services.owner_channel_erasure import OwnerChannelErasure
from app.services.shipments.coordinator import ShipmentCoordinator
from app.services.shipments.proposals import RiskRefreshRequested

log = get_logger("maintenance")

TENANT_SWEEP_TASK = "eximflow.maintenance.tenant_sweep"


@dataclass(frozen=True)
class MaintenanceSettings:
    partition_months_ahead: int = 3
    idempotency_purge_batch: int = 10_000
    # Providers retry webhooks for days (Svix ~3 days); keep the replay log well past that.
    webhook_retention: timedelta = timedelta(days=30)
    webhook_purge_batch: int = 10_000
    # The audit of API key use and the outbound webhook delivery log (ADR 0146-0147); by
    # default from API_KEY_LOG_RETENTION_DAYS and WEBHOOK_DELIVERY_RETENTION_DAYS.
    api_key_log_retention: timedelta = field(
        default_factory=lambda: timedelta(days=get_settings().api_key_log_retention_days)
    )
    webhook_delivery_retention: timedelta = field(
        default_factory=lambda: timedelta(days=get_settings().webhook_delivery_retention_days)
    )
    # A revoked WhatsApp link keeps its number this long (#1076); by default from
    # USER_CHANNEL_REVOKED_RETENTION_DAYS.
    user_channel_revoked_retention: timedelta = field(
        default_factory=lambda: timedelta(days=get_settings().user_channel_revoked_retention_days)
    )
    max_tenants: int = 5_000
    # A document still `pending` this long after its last update lost its render task.
    render_stuck_after: timedelta = timedelta(minutes=15)
    render_requeue_batch: int = 100
    risk_batch: int = 1_000


@dataclass
class PurgeReport:
    idempotency_keys: int = 0
    webhook_events: int = 0
    api_key_requests: int = 0
    webhook_deliveries: int = 0
    user_channels: int = 0


@dataclass
class SweepReport:
    shipments_checked: int = 0
    risk_changed: int = 0
    documents_requeued: int = 0
    errors: list[str] = field(default_factory=list)


def month_start(at: datetime) -> date:
    return date(at.year, at.month, 1)


class MaintenanceService:
    def __init__(self, sessions: SessionMaker, settings: MaintenanceSettings | None = None) -> None:
        self._sessions = sessions
        self._settings = settings or MaintenanceSettings()

    # ---------------------------------------------------------------- cell level

    async def ensure_partitions(self, *, now: datetime) -> dict[str, int]:
        """This month and the next `partition_months_ahead`, for every partitioned table."""
        async with system_session(self._sessions) as s:
            return await MaintenanceRepository(s).ensure_partitions(
                first_month=month_start(now), months=self._settings.partition_months_ahead + 1
            )

    async def purge(self, *, now: datetime) -> PurgeReport:
        async with system_session(self._sessions) as s:
            repo = MaintenanceRepository(s)
            report = PurgeReport(
                idempotency_keys=await repo.purge_idempotency_keys(
                    at=now, limit=self._settings.idempotency_purge_batch
                ),
                webhook_events=await repo.purge_webhook_events(
                    before=now - self._settings.webhook_retention,
                    limit=self._settings.webhook_purge_batch,
                ),
                api_key_requests=await ApiKeyRequestRepository(s).purge_requests(
                    before=now - self._settings.api_key_log_retention,
                    limit=self._settings.webhook_purge_batch,
                ),
                webhook_deliveries=await WebhookDeliveryRepository(s).purge(
                    before=now - self._settings.webhook_delivery_retention,
                    limit=self._settings.webhook_purge_batch,
                ),
            )
        # Linked numbers (#1076, #1092): masks outbox items in the workspaces first, then blanks.
        report.user_channels = await OwnerChannelErasure(self._sessions).purge_revoked(
            now - self._settings.user_channel_revoked_retention,
            self._settings.webhook_purge_batch,
            at=now,
        )
        return report

    async def fan_out(self, queue: TaskQueue) -> int:
        async with system_session(self._sessions) as s:
            tenants = await MaintenanceRepository(s).active_tenant_ids(
                limit=self._settings.max_tenants
            )
        for tenant_id in tenants:
            ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
            await queue.enqueue(TENANT_SWEEP_TASK, ctx, {})
        return len(tenants)

    # ---------------------------------------------------------------- per tenant

    async def sweep_tenant(
        self, ctx: TenantContext, queue: TaskQueue, *, now: datetime
    ) -> SweepReport:
        report = SweepReport()
        await self._refresh_risk(ctx, now=now, report=report)
        await self._requeue_renders(ctx, queue, now=now, report=report)
        return report

    async def _refresh_risk(
        self, ctx: TenantContext, *, now: datetime, report: SweepReport
    ) -> None:
        async with tenant_session(ctx, self._sessions) as session:
            uow = UnitOfWork(session)
            coordinator = ShipmentCoordinator(ctx, uow.shipments)
            shipments = await uow.shipments.shipments.active()
            for shipment in shipments[: self._settings.risk_batch]:
                report.shipments_checked += 1
                try:
                    async with uow.savepoint():
                        result = await coordinator.apply(shipment.id, RiskRefreshRequested())
                except AppError as exc:  # one shipment must not stop the sweep
                    report.errors.append(f"{shipment.id}: {exc.message}")
                    continue
                if result.changed:
                    report.risk_changed += 1

    async def _requeue_renders(
        self, ctx: TenantContext, queue: TaskQueue, *, now: datetime, report: SweepReport
    ) -> None:
        async with tenant_session(ctx, self._sessions) as session:
            ids = await StuckDocumentRepository(session).claim_stuck_pending(
                before=now - self._settings.render_stuck_after,
                now=now,
                limit=self._settings.render_requeue_batch,
            )
        for document_id in ids:
            await queue.enqueue(
                RENDER_TASK, ctx, {"document_id": str(document_id)}, queue=TaskQueueName.INGEST
            )
            report.documents_requeued += 1
        if ids:
            log.info("documents_render_requeued", count=len(ids), tenant_id=str(ctx.tenant_id))
