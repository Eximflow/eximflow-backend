"""Timer handlers owned by the Smart inbox (ADR 0022 registry, ADR 0050). Both are idempotent.

- `intake.commitment_check` fires at the promised time + 15 minutes. If an inbound message (with a
  file, when a document was promised) arrived in the conversation since the promise, the
  commitment is fulfilled. Otherwise Follow-ups opens a commitment chase
  (`FollowUpService.open_commitment`, ADR 0063) and runs its first step at once: a reminder
  proposed through `ApprovalService`. On a held conversation, or with no party on record, it is
  only marked overdue for a person.
- `products.index` (re)indexes one product in the `products` vector collection, or removes it
  when the product is gone.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING

from app.clients.embeddings.factory import get_embeddings
from app.clients.vectors.factory import get_vector_store
from app.core import clock, copy
from app.core.ai_features import AIFeature, AIMode
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.intake_constants import CommitmentStatus
from app.core.logging import get_logger
from app.core.shadow import ShadowJob
from app.core.tenancy import TenantContext
from app.db.vectors import VectorRepository
from app.models.intake import Commitment
from app.repositories.activity import EventRepository
from app.repositories.ai_feature import AIFeatureSettingRepository
from app.repositories.memory import MemoryItemRepository
from app.repositories.unit_of_work import UnitOfWork
from app.services.ai_feature_service import feature_enabled, feature_mode
from app.services.approval_service import ApprovalService, ApprovalSettings
from app.services.follow_up_service import FollowUpService, FollowUpServiceSettings
from app.services.followups.memory import ConfirmedMemoryFacts
from app.services.product_index_service import ProductIndexService
from app.services.shadow.dry_runs import follow_up_enricher, run_dry

if TYPE_CHECKING:  # timer_handlers imports this module to build its registry
    from app.services.timer_handlers import TimerHandler, TimerJob

log = get_logger("intake.timers")

SUBJECT = "message_thread"


def default_approval_settings() -> ApprovalSettings:
    settings = get_settings()
    return ApprovalSettings(
        undo_window=timedelta(seconds=settings.outbox_undo_window_s),
        raise_after=settings.approvals_raise_after,
        app_link_domains=frozenset(d.lower() for d in settings.app_link_domains),
    )


async def _chase_in_shadow(
    ctx: TenantContext,
    uow: UnitOfWork,
    commitment: Commitment,
    party_id: uuid.UUID,
    shipment_id: uuid.UUID | None,
) -> None:
    """The overdue promise's first chase, measured in a dry run (ADR 0212)."""
    item = copy.FOLLOW_UPS[
        "commitment_documents" if commitment.involves_document else "commitment_update"
    ]

    async def chase(approvals: ApprovalService) -> None:
        follow_ups = FollowUpService(
            ctx,
            uow.follow_ups,
            approvals,
            memory=ConfirmedMemoryFacts(uow.repo(MemoryItemRepository)),
            settings=FollowUpServiceSettings.from_config(),
        )
        await follow_ups.open_commitment(
            key=str(commitment.id),
            item=item,
            party_id=party_id,
            due_at=commitment.due_at,
            shipment_id=shipment_id,
            commitment_id=commitment.id,
            start_now=True,
        )

    try:
        await run_dry(
            ctx,
            uow.timers.db,
            ShadowJob.FOLLOW_UPS,
            chase,
            enrich=follow_up_enricher(uow.follow_ups),
        )
    except AppError as exc:
        log.warning("follow_up_shadow_refused", error=type(exc).__name__)


def make_commitment_check(
    settings: Callable[[], ApprovalSettings] = default_approval_settings,
) -> TimerHandler:
    async def handle(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
        repos = uow.intake
        commitment = await repos.commitments.get_for_update(job.subject_id)
        if commitment is None or commitment.status != CommitmentStatus.OPEN.value:
            return
        promise_message = await repos.lookup.message(commitment.message_id)
        after = promise_message.created_at if promise_message else commitment.created_at
        received = await repos.lookup.later_inbound(
            commitment.thread_id,
            after,
            with_attachments=commitment.involves_document,
            sent_after=promise_message.sent_at if promise_message else None,
        )
        events = EventRepository(uow.timers.db)
        if received is not None:
            commitment.status = CommitmentStatus.FULFILLED.value
            commitment.resolved_at = clock.now()
            commitment.resolved_by_message_id = received.id
            await repos.commitments.flush()
            return
        thread = await repos.lookup.thread(commitment.thread_id)
        party_id = thread.party_id if thread else None
        # Follow-ups off (ADR 0080): nothing is chased on its own; a person sees it overdue. In
        # shadow (ADR 0212) the same happens, and the chase is measured in a dry run.
        mode = await feature_mode(uow.repo(AIFeatureSettingRepository), AIFeature.FOLLOW_UPS)
        chase = mode is AIMode.ON
        if (
            mode is AIMode.SHADOW
            and thread is not None
            and party_id is not None
            and not thread.held
        ):
            await _chase_in_shadow(ctx, uow, commitment, party_id, thread.shipment_id)
        if thread is None or party_id is None or thread.held or not chase:
            commitment.status = CommitmentStatus.OVERDUE.value
            await repos.commitments.flush()
            await events.append(
                ctx,
                type="inbox.commitment_overdue",
                subject_type=SUBJECT,
                subject_id=commitment.thread_id,
                payload={"commitment_id": str(commitment.id), "follow_up": False},
            )
            return
        # Follow-ups owns the chase from here (ADR 0054, 0063): recipient, channel and language
        # from master data and confirmed memory, escalation, quiet hours. The item is a fixed
        # label, never words from the message.
        item = copy.FOLLOW_UPS[
            "commitment_documents" if commitment.involves_document else "commitment_update"
        ]
        party = await repos.lookup.party(party_id)
        name = (party.display_name or party.legal_name) if party else ""
        follow_ups = FollowUpService(
            ctx,
            uow.follow_ups,
            ApprovalService(ctx, uow.approvals, settings=settings()),
            memory=ConfirmedMemoryFacts(uow.repo(MemoryItemRepository)),
            settings=FollowUpServiceSettings.from_config(),
        )
        try:
            async with uow.savepoint():
                row = await follow_ups.open_commitment(
                    key=str(commitment.id),
                    item=item,
                    party_id=party_id,
                    due_at=commitment.due_at,
                    shipment_id=thread.shipment_id,
                    commitment_id=commitment.id,
                    ref=name or None,
                    start_now=True,
                )
        except AppError as exc:
            log.warning("follow_up_refused", error=type(exc).__name__)
            commitment.status = CommitmentStatus.OVERDUE.value
            await repos.commitments.flush()
            return
        approval_id = row.last_approval_id
        commitment.status = (
            CommitmentStatus.FOLLOW_UP_PROPOSED.value
            if approval_id is not None
            else CommitmentStatus.OVERDUE.value
        )
        commitment.approval_id = approval_id
        await repos.commitments.flush()
        await events.append(
            ctx,
            type="inbox.commitment_overdue",
            subject_type=SUBJECT,
            subject_id=thread.id,
            payload={
                "commitment_id": str(commitment.id),
                "follow_up": True,
                "follow_up_id": str(row.id),
                "approval_id": str(approval_id) if approval_id else None,
            },
        )

    return handle


def default_product_index() -> ProductIndexService:
    return ProductIndexService(VectorRepository(get_vector_store()), get_embeddings())


def make_product_index(
    build: Callable[[], ProductIndexService] = default_product_index,
) -> TimerHandler:
    async def handle(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
        if not await feature_enabled(uow.repo(AIFeatureSettingRepository), AIFeature.SMART_INBOX):
            # The index serves Smart inbox linking only; catch up with scripts/rebuild_vectors.py.
            return
        items = await uow.intake.lookup.products([job.subject_id])
        service = build()
        if items:
            await service.index(ctx, items[0])
        else:
            await service.remove(ctx, job.subject_id)

    return handle
