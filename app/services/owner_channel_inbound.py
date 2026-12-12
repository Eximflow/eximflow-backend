"""`POST /api/v1/webhooks/owner-whatsapp`: messages from members' own phones (#124, ADR 0210 §7).

1. The provider signature is checked over the raw body (`OwnerWhatsApp.verify_webhook`); a bad or
   missing one, or a deployment with the channel off, is 401.
2. Each message is claimed in the global replay log (`webhook_events`, source `owner_whatsapp`)
   under its provider message id with a row lock: a redelivery (or a concurrent duplicate) is a
   no-op.
3. The sender is found from the number: the live verified link (`user_channels`, global), then
   its active workspace, where the person must still be an active member; otherwise the message is
   acknowledged and ignored. The link's `last_inbound_at` opens WhatsApp's 24-hour window.
4. The normalised message is stored in that workspace's object storage and a domain event
   `owner_channel.message_received` records it. Media is copied by a task straight away (the
   provider's media URLs live about 5 minutes). Text is only stored and acknowledged until the
   owner Purser (AG3.4) reads it; button taps are stored for phone approvals (#125). Member
   inbound never goes into `messages` (that is `member_whatsapp`, #659). Message text is
   untrusted (hard rule 3): nothing here acts on it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Literal

from pydantic import JsonValue

from app.clients.owner_whatsapp.base import (
    InboundEvent,
    InboundParseError,
    OwnerWhatsApp,
    OwnerWhatsAppError,
)
from app.clients.queue.base import TaskQueue
from app.clients.storage.base import ObjectStorage
from app.core import clock
from app.core.constants import ActorType, TaskQueueName
from app.core.exceptions import BadRequestError, UnauthorizedError
from app.core.integration_constants import WebhookEventStatus, WebhookSource
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import (
    MEDIA_COPY_TASK,
    OWNER_VOICE_NOTE_TASK,
    OWNER_WHATSAPP_SUBJECT,
    InboundKind,
)
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.activity import EventRepository
from app.repositories.integration import WebhookEventRepository
from app.repositories.owner_channel import OwnerChannelDirectory, UserChannelRepository
from app.services.member_whatsapp.forwards import MEMBER_FORWARD_TASK, is_message  # --- #659

log = get_logger("owner_whatsapp.inbound")


def is_audio(event: InboundEvent) -> bool:
    """A media message whose declared type is audio (#1102). The bytes are sniffed again before
    anything is stored; the declared type only decides whether to try."""
    return (
        event.kind is InboundKind.MEDIA
        and event.media is not None
        and event.media.mime_type.lower().startswith("audio/")
    )


SOURCE = WebhookSource.OWNER_WHATSAPP.value
HANDLED = frozenset(
    {WebhookEventStatus.ENQUEUED, WebhookEventStatus.PROCESSED, WebhookEventStatus.IGNORED}
)
type Outcome = Literal["processed", "duplicate", "ignored"]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:40]


def inbound_key(provider_message_id: str) -> str:
    return f"owner-whatsapp/inbound/{_digest(provider_message_id)}.json"


def media_key(provider_message_id: str) -> str:
    return f"owner-whatsapp/media/{_digest(provider_message_id)}"


def overall(outcomes: list[Outcome]) -> Outcome:
    if "processed" in outcomes:
        return "processed"
    if outcomes and all(o == "duplicate" for o in outcomes):
        return "duplicate"
    return "ignored"


class OwnerWhatsAppInbound:
    def __init__(
        self,
        sessions: SessionMaker,
        *,
        port: OwnerWhatsApp | None,
        storage: ObjectStorage,
        queue: TaskQueue,
    ) -> None:
        self._sessions = sessions
        self._port = port
        self._storage = storage
        self._queue = queue
        # --- #125 phone approvals: a tapped approval button decides through its one-time token.
        from app.services.phone_approval_service import PhoneApprovalButtons

        self._buttons = PhoneApprovalButtons(sessions)

    async def receive(self, body: bytes, headers: Mapping[str, str]) -> Outcome:
        if self._port is None or not self._port.verify_webhook(headers, body):
            log.warning("owner_whatsapp_webhook_rejected", channel_on=self._port is not None)
            raise UnauthorizedError("Invalid webhook signature.")
        try:
            events = self._port.parse_inbound(body)
        except InboundParseError as exc:
            raise BadRequestError("The webhook body is not a WhatsApp event.") from exc
        body_sha = hashlib.sha256(body).hexdigest()
        return overall([await self._one(event, body_sha) for event in events])

    async def _one(self, event: InboundEvent, body_sha: str) -> Outcome:
        now = clock.now()
        async with system_session(self._sessions) as s:
            replay = WebhookEventRepository(s)
            row, _ = await replay.claim(
                source=SOURCE,
                event_id=event.provider_message_id,
                event_type=event.kind.value,
                body_sha256=body_sha,
                now=now,
            )
            if WebhookEventStatus(row.status) in HANDLED:
                return "duplicate"
            link = await UserChannelRepository(s).verified_by_address(event.from_number, lock=True)
            if link is None or link.active_tenant_id is None:
                await replay.finish(
                    row, WebhookEventStatus.IGNORED, now=now, error="unknown number"
                )
                return "ignored"
            ctx = TenantContext(tenant_id=link.active_tenant_id, actor_type=ActorType.SYSTEM)
            async with tenant_session(ctx, self._sessions) as t:
                member = await OwnerChannelDirectory(t).active_membership(link.user_id)
            if member is None:
                await replay.finish(row, WebhookEventStatus.IGNORED, now=now, error="not a member")
                return "ignored"
            link.last_inbound_at = now
            await UserChannelRepository(s).flush()
            stored = inbound_key(event.provider_message_id)
            await self._storage.put(
                ctx, stored, event.model_dump_json().encode(), "application/json"
            )
            copy_to: str | None = None
            if event.media is not None:
                copy_to = media_key(event.provider_message_id)
                task: dict[str, JsonValue] = {
                    "media_id": event.media.media_id,
                    "mime_type": event.media.mime_type,
                    "key": copy_to,
                }
                await self._queue.enqueue(MEDIA_COPY_TASK, ctx, task, queue=TaskQueueName.INGEST)
            async with tenant_session(ctx, self._sessions) as t:
                await EventRepository(t).append(
                    ctx,
                    type="owner_channel.message_received",
                    subject_type=OWNER_WHATSAPP_SUBJECT,
                    subject_id=link.id,
                    payload={
                        "kind": event.kind.value,
                        "storage_key": stored,
                        "media_key": copy_to,
                        "audience_user_ids": [str(link.user_id)],
                    },
                )
            # --- #659 member WhatsApp: a text or media message also goes to the member's inbox; the
            # task checks the member's access again and stores it (ADR 0217). Button taps and other
            # events stay on this path only.
            if is_message(event):
                await self._queue.enqueue(
                    MEMBER_FORWARD_TASK,
                    ctx,
                    {"event": event.model_dump(mode="json")},
                    queue=TaskQueueName.INGEST,
                )
            # --- end #659
            # --- #1102 owner voice notes: an audio message from a live, non-suspended link is
            # stored as a voice note by a task (the media URL is short-lived; the task fetches it).
            if is_audio(event) and not (
                link.suspended_until is not None and link.suspended_until > now
            ):
                await self._queue.enqueue(
                    OWNER_VOICE_NOTE_TASK,
                    ctx,
                    {
                        "event": event.model_dump(mode="json"),
                        "membership_id": str(member),
                    },
                    queue=TaskQueueName.INGEST,
                )
            # --- end #1102
            # --- #125 phone approvals: only a button tap can decide (free text never does).
            if event.kind is InboundKind.BUTTON:
                await self._buttons.handle(
                    tenant_id=link.active_tenant_id,
                    user_id=link.user_id,
                    user_channel_id=link.id,
                    address=event.from_number,  # = link.address (found by it); #1076 made the column nullable
                    suspended_until=link.suspended_until,
                    button_id=event.button_id,
                    provider_message_id=event.provider_message_id,
                )
            # --- #130 owner Purser: a text is the member's question; a task answers it on
            # WhatsApp (no model call here). The text travels as data; Purser's turn decides.
            purser_text = (event.text or "").strip()
            if event.kind is InboundKind.TEXT and purser_text:
                from app.core.owner_purser_constants import OWNER_PURSER_TASK

                await self._queue.enqueue(
                    OWNER_PURSER_TASK,
                    ctx,
                    {
                        "user_id": str(link.user_id),
                        "user_channel_id": str(link.id),
                        "message_key": event.provider_message_id,
                        "text": purser_text,
                    },
                    queue=TaskQueueName.AI_FAST,
                )
            # --- end #130
            await replay.finish(
                row,
                WebhookEventStatus.ENQUEUED if copy_to else WebhookEventStatus.PROCESSED,
                now=clock.now(),
                error=None,
            )
            return "processed"


async def copy_media(
    ctx: TenantContext,
    port: OwnerWhatsApp,
    storage: ObjectStorage,
    *,
    media_id: str,
    key: str,
    mime_type: str,
) -> Literal["copied", "exists"]:
    """Copy one inbound media file into the workspace's storage. Idempotent: a file already at
    `key` is kept. A retryable provider error propagates (the task retries); a final one too."""
    if await storage.size(ctx, key) is not None:
        return "exists"
    content = await port.download_media(media_id)
    await storage.put(ctx, key, content.data, content.mime_type or mime_type)
    return "copied"


__all__ = ["OwnerWhatsAppError", "OwnerWhatsAppInbound", "copy_media", "inbound_key", "media_key"]
