"""Outbox action `approval.select_freight_quote` (ADR 0057 follow-up, ADR 0063).

Runs in the dispatcher's claim transaction once a person approved choosing a quote (or a tenant
policy allowed it). It marks the quote selected, then drafts the booking request to the provider
through Approvals (FreightGraph's booking request): selecting commits our side, the message to the
forwarder still waits for a person. Idempotent: a selected or booked quote is left alone, and the
booking request is deduped per quote. A quote that can no longer be chosen (expired, unchecked,
withdrawn) refuses the action (`ConflictError` -> the item fails visibly as `refused`).
"""

from __future__ import annotations

import uuid

from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories
from app.repositories.tracking_unit import TrackingUnit
from app.services.approval_service import ApprovalService, ApprovalSettings
from app.services.freight_quote_service import FreightQuoteService

log = get_logger("freight.selection")


def _quote_id(item: OutboxItem) -> uuid.UUID | None:
    payload = item.payload if isinstance(item.payload, dict) else {}
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    raw = payload.get("subject_id") or (inner or {}).get("quote_id")
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


async def handle_select_freight_quote(
    ctx: TenantContext, repos: ApprovalRepositories, item: OutboxItem
) -> None:
    quote_id = _quote_id(item)
    if quote_id is None:
        return
    unit = TrackingUnit.on(repos.session)
    approvals = ApprovalService(ctx, unit.approvals, settings=ApprovalSettings.from_config())
    service = FreightQuoteService(ctx, unit, approvals=approvals)
    selected = await service.apply_selection(quote_id, approval_id=item.approval_id)
    if selected is None:
        return
    try:
        async with repos.session.begin_nested():
            await service.booking_request(quote_id)
    except AppError as exc:
        # The choice stands; a person drafts the booking (e.g. the provider has no email).
        log.info("booking_request_not_drafted", quote_id=str(quote_id), error=type(exc).__name__)
