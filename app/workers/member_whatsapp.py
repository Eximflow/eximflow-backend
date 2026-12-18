"""Member WhatsApp (#659, ADR 0217): put one member message into their active workspace's inbox.

Enqueued by #124's owner WhatsApp webhook for each text or media message from a linked number.
Not a `TenantTask`: it starts without a tenant (the `tenant_ctx` the queue adds is ignored), finds
the member's active workspace from the number when it runs, and enters that tenant itself.
Idempotent: the message key claim in intake makes a redelivered task a no-op.
"""

from __future__ import annotations

from typing import Any

from pydantic import JsonValue, ValidationError

from app.clients.owner_whatsapp.base import InboundEvent, OwnerWhatsAppError
from app.clients.owner_whatsapp.factory import get_owner_whatsapp
from app.clients.queue.factory import get_task_queue
from app.core import channel_hold, clock
from app.core.logging import get_logger
from app.db.session import SessionFactory
from app.services.ai_feature_service import AIFeatureGate
from app.services.member_whatsapp.forwards import MEMBER_FORWARD_TASK, MemberForwardService
from app.workers.celery_app import celery_app
from app.workers.runner import run_async

log = get_logger("worker.member_whatsapp")


class MemberForwardRetryError(Exception):
    """The provider was unavailable (media download): Celery tries again."""


def parse_event(event: dict[str, JsonValue]) -> InboundEvent:
    """The event as the webhook serialised it; a missing timestamp means now."""
    raw: dict[str, Any] = dict(event)
    if not raw.get("received_at"):
        raw["received_at"] = clock.now().isoformat()
    return InboundEvent.model_validate(raw)


async def member_forward_body(service: MemberForwardService, event: dict[str, JsonValue]) -> str:
    if channel_hold.blocked("whatsapp"):
        return "ignored"
    try:
        parsed = parse_event(event)
    except ValidationError:
        log.warning("member_forward_unreadable")
        return "skipped"
    try:
        outcome = await service.receive(parsed)
    except OwnerWhatsAppError as exc:
        if exc.retryable:
            raise MemberForwardRetryError(str(exc)) from exc
        raise
    if not outcome.stored:
        return f"refused:{outcome.refusal}"
    return "duplicate" if outcome.duplicate else "stored"


@celery_app.task(
    name=MEMBER_FORWARD_TASK,
    autoretry_for=(MemberForwardRetryError,),
    retry_backoff=True,
    retry_backoff_max=60,
    max_retries=5,
)
def member_whatsapp_forward(
    event: dict[str, JsonValue], tenant_ctx: dict[str, JsonValue] | None = None
) -> str:
    port = get_owner_whatsapp()
    if port is None:
        log.warning("member_forward_channel_off")
        return "skipped"
    # Celery discovers this module while ingest itself is still importing.
    from app.workers.ingest import build_intake_service

    service = MemberForwardService(
        SessionFactory,
        intake=build_intake_service(),
        port=port,
        features=AIFeatureGate.on(SessionFactory),
        queue=get_task_queue(),
    )
    return run_async(member_forward_body(service, event))
