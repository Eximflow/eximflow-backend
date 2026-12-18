"""Member WhatsApp channel, part 1 (#659, ADR 0217): what a member sends the one EximFlow number
lands in the inbox of their active workspace.

1. Only messages count: status, receipt and button events are `UNSUPPORTED` (button taps stay on
   #124's path for phone approvals).
2. The sender is found from the number through #124's global `user_channels` link (live, verified,
   not suspended, with an active workspace), outside any tenant. Every other read and write runs
   in a tenant session of that workspace, as the member.
3. The workspace must not be on a platform hold, and the member must be an active member with
   `trade:write` (fixed or custom role). Otherwise nothing is stored (no key, thread or message)
   and `member_forward_refused` is logged with the number masked.
4. Media is fetched once through the port straight away (provider URLs live about 5 minutes) and
   handed to intake as inline bytes; intake hashes, size-limits and screens it.
5. `IntakeService.ingest` stores it on the channel `whatsapp_member` (idempotent on the provider
   message id), in the member's open thread from the last 60 seconds or a new one, assigned to the
   member. Then the Smart inbox analysis is queued unless the workspace has it off.

Forwarded content is untrusted (hard rule 3) and has no sender: `from_address` stays NULL and a
party is never set or created from the sender; intake finds records from references only. This
part sends nothing on WhatsApp and calls no model.

TODO(verify): Meta Cloud API's forwarded flags (`context.forwarded`, `frequently_forwarded`), the
caption field and the mime types it reports for voice notes (`audio/ogg; codecs=opus`) and
exported chats (`text/plain`, `application/zip`); built and tested against #124's fake only.
"""

from __future__ import annotations

import mimetypes
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final

from app.clients.owner_whatsapp.base import InboundEvent, OwnerWhatsApp, OwnerWhatsAppError
from app.clients.queue.base import TaskQueue
from app.core import channel_hold, clock, tenancy
from app.core.ai_features import AIFeature, AIMode
from app.core.constants import ActorType, TaskQueueName
from app.core.intake_constants import INTAKE_TASK
from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import InboundKind
from app.core.permissions import Permission
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.member_whatsapp import (
    MemberWhatsAppRepository,
    RecentThread,
    member_thread_prefix,
)
from app.repositories.message import MessageKeyRepository
from app.repositories.owner_channel import UserChannelRepository
from app.repositories.records import Member, MemberDirectory
from app.services.ai_feature_service import AIFeatureGate
from app.services.inbound_parking import workspace_hold
from app.services.intake.normalize import AttachmentRef, NormalizedMessage
from app.services.intake_service import MAX_ATTACHMENT_BYTES, IntakeService

log = get_logger("member_whatsapp.forwards")

# The Celery task that runs `MemberForwardService.receive` (queue `ingest`), enqueued by #124's
# webhook with `{"event": <InboundEvent as JSON>}`.
MEMBER_FORWARD_TASK: Final = "eximflow.member_whatsapp_forward"
# Messages from the same member within this window are one inbox item (ADR 0217).
GROUPING_WINDOW: Final = timedelta(seconds=60)
MAX_THREAD_KEY = 255
_MESSAGE_KINDS = frozenset({InboundKind.TEXT, InboundKind.MEDIA})
# Extensions for the types members send most; anything else asks `mimetypes`.
_EXTENSIONS: Final[dict[str, str]] = {
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "video/mp4": "mp4",
    "text/plain": "txt",
    "application/zip": "zip",
}


class ForwardRefusal(StrEnum):
    UNKNOWN_NUMBER = "unknown_number"  # no live verified link for (whatsapp, address)
    SUSPENDED = "suspended"  # suspended_until > now
    NO_ACTIVE_WORKSPACE = "no_active_workspace"
    NOT_A_MEMBER = "not_a_member"  # no active membership / inactive user
    NOT_ALLOWED = "not_allowed"  # lacks trade:write
    WORKSPACE_HELD = "workspace_held"
    UNSUPPORTED = "unsupported"  # status/receipt/button events: not a message


@dataclass(frozen=True, slots=True)
class ForwardOutcome:
    stored: bool
    refusal: ForwardRefusal | None = None
    tenant_id: uuid.UUID | None = None
    message_id: uuid.UUID | None = None
    thread_id: uuid.UUID | None = None
    duplicate: bool = False
    analysed: bool = False  # INTAKE_TASK enqueued


@dataclass(frozen=True, slots=True)
class LinkView:
    """What the decision needs from the member's `user_channels` row."""

    user_id: uuid.UUID
    active_tenant_id: uuid.UUID | None
    suspended_until: datetime | None


@dataclass(frozen=True, slots=True)
class MediaFile:
    filename: str
    mime_type: str
    provider_ref: str
    content: bytes | None
    size: int | None


# ---------------------------------------------------------------------------------- pure


def mask_number(number: str) -> str:
    """Only the last 4 digits, for logs."""
    digits = re.sub(r"\D", "", number)
    return f"***{digits[-4:]}" if digits else "***"


def is_message(event: InboundEvent) -> bool:
    """A text or media message with something in it (not a status, receipt or button tap)."""
    if event.kind not in _MESSAGE_KINDS:
        return False
    return bool(
        event.media is not None or (event.text or "").strip() or (event.caption or "").strip()
    )


def link_refusal(link: LinkView | None, now: datetime) -> ForwardRefusal | None:
    if link is None:
        return ForwardRefusal.UNKNOWN_NUMBER
    if link.suspended_until is not None and link.suspended_until > now:
        return ForwardRefusal.SUSPENDED
    if link.active_tenant_id is None:
        return ForwardRefusal.NO_ACTIVE_WORKSPACE
    return None


def member_refusal(*, held: bool, member: Member | None) -> ForwardRefusal | None:
    if held:
        return ForwardRefusal.WORKSPACE_HELD
    if member is None:
        return ForwardRefusal.NOT_A_MEMBER
    if Permission.TRADE_WRITE not in member.permissions:
        return ForwardRefusal.NOT_ALLOWED
    return None


def sent_at_of(event: InboundEvent) -> datetime:
    at = event.received_at
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def thread_key_for(
    user_id: uuid.UUID,
    provider_message_id: str,
    recent: RecentThread | None,
    sent_at: datetime,
) -> str:
    """The member's open thread when its last message is at most 60 s before this one; otherwise a
    new thread keyed by this message."""
    if recent is not None and sent_at - recent.last_message_at <= GROUPING_WINDOW:
        return recent.external_thread_id
    return f"{member_thread_prefix(user_id)}{provider_message_id}"[:MAX_THREAD_KEY]


def media_filename(provider_message_id: str, mime_type: str, given: str | None) -> str:
    """The provider's file name, or `whatsapp-<message id suffix>.<ext from the type>`."""
    if given and given.strip():
        return given.strip()[:300]
    base = mime_type.split(";", 1)[0].strip().lower()
    ext = _EXTENSIONS.get(base)
    if ext is None:
        guessed = mimetypes.guess_extension(base) if base else None
        ext = guessed.lstrip(".") if guessed else "bin"
    suffix = re.sub(r"[^A-Za-z0-9]", "", provider_message_id)[-12:] or "file"
    return f"whatsapp-{suffix}.{ext}"


def to_normalized(
    event: InboundEvent,
    *,
    user_id: uuid.UUID,
    member_number: str,
    member_name: str | None,
    thread_key: str,
    media: MediaFile | None,
) -> NormalizedMessage:
    """The inbox message for one member event. A forward has no sender: `from_address` and
    `from_name` stay empty and the member is recorded as `forwarded_by`."""
    forwarded = event.forwarded
    attachments: tuple[AttachmentRef, ...] = ()
    if media is not None:
        attachments = (
            AttachmentRef(
                filename=media.filename,
                mime_type=media.mime_type,
                size=media.size,
                provider_ref=media.provider_ref,
                content=media.content,
            ),
        )
    return NormalizedMessage(
        provider=IntegrationProvider.WHATSAPP,
        channel=ThreadChannel.WHATSAPP_MEMBER,
        provider_message_id=event.provider_message_id,
        external_thread_id=thread_key,
        subject=None,
        from_address=None if forwarded else member_number,
        from_name=None if forwarded else member_name,
        to=(),
        cc=(),
        sent_at=sent_at_of(event),
        text=event.text or event.caption or "",
        html=None,
        attachments=attachments,
        is_forwarded=forwarded,
        forwarded_by=member_number if forwarded else None,
        original_from=None,
        sent_by_user_id=user_id,
    )


# ---------------------------------------------------------------------------------- service


class MemberForwardService:
    def __init__(
        self,
        sessions: SessionMaker,
        *,
        intake: IntakeService,
        port: OwnerWhatsApp,
        features: AIFeatureGate,
        queue: TaskQueue,
    ) -> None:
        self._sessions = sessions
        self._intake = intake
        self._port = port
        self._features = features
        self._queue = queue

    async def receive(self, event: InboundEvent) -> ForwardOutcome:
        if channel_hold.blocked("whatsapp"):
            return ForwardOutcome(stored=False, refusal=ForwardRefusal.NOT_ALLOWED)
        masked = mask_number(event.from_number)
        if not is_message(event):
            return _refused(ForwardRefusal.UNSUPPORTED, masked, event)
        async with system_session(self._sessions) as s:
            row = await UserChannelRepository(s).verified_by_address(event.from_number)
            link = (
                LinkView(row.user_id, row.active_tenant_id, row.suspended_until)
                if row is not None
                else None
            )
        refusal = link_refusal(link, clock.now())
        if refusal is not None or link is None or link.active_tenant_id is None:
            return _refused(refusal or ForwardRefusal.UNKNOWN_NUMBER, masked, event)
        tenant_id = link.active_tenant_id
        ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.HUMAN, actor_id=link.user_id)
        with tenancy.use(ctx):
            return await self._in_workspace(ctx, link.user_id, event, masked)

    async def _in_workspace(
        self, ctx: TenantContext, user_id: uuid.UUID, event: InboundEvent, masked: str
    ) -> ForwardOutcome:
        sent_at = sent_at_of(event)
        recent: RecentThread | None = None
        known = False
        async with tenant_session(ctx, self._sessions) as t:
            held = await workspace_hold(t, ctx.tenant_id) is not None
            member = None if held else (await MemberDirectory(t).by_ids([user_id])).get(user_id)
            refusal = member_refusal(held=held, member=member)
            if refusal is None:
                recent = await MemberWhatsAppRepository(t).recent_member_thread(
                    user_id, sent_at - GROUPING_WINDOW
                )
                # A redelivered event: intake answers `duplicate` from its key, so the media is
                # not downloaded again.
                key = await MessageKeyRepository(t).find(
                    IntegrationProvider.WHATSAPP.value, event.provider_message_id
                )
                known = key is not None
        if refusal is not None or member is None:
            return _refused(
                refusal or ForwardRefusal.NOT_A_MEMBER, masked, event, tenant_id=ctx.tenant_id
            )
        msg = to_normalized(
            event,
            user_id=user_id,
            member_number=event.from_number,
            member_name=member.full_name,
            thread_key=thread_key_for(user_id, event.provider_message_id, recent, sent_at),
            media=None if known else await self._media(event),
        )
        outcome = await self._intake.ingest(ctx, msg, connection_id=None, account_id=None)
        analysed = False
        if outcome.message_id is not None:
            if await self._features.mode(ctx, AIFeature.SMART_INBOX) is AIMode.OFF:
                # Smart inbox off (ADR 0080): stored and shown under "Mine", not analysed.
                log.info("intake_not_queued_ai_off", message_id=str(outcome.message_id))
            else:
                # Also on a duplicate (as `ingest_message_body`): the workflow skips messages it
                # has already analysed.
                await self._queue.enqueue(
                    INTAKE_TASK,
                    ctx,
                    {"message_id": str(outcome.message_id)},
                    queue=TaskQueueName.AI_FAST,
                )
                analysed = True
        log.info(
            "member_forward_stored",
            number=masked,
            tenant_id=str(ctx.tenant_id),
            message_id=str(outcome.message_id) if outcome.message_id else None,
            duplicate=outcome.duplicate,
            forwarded=event.forwarded,
            analysed=analysed,
        )
        return ForwardOutcome(
            stored=True,
            tenant_id=ctx.tenant_id,
            message_id=outcome.message_id,
            thread_id=outcome.thread_id,
            duplicate=outcome.duplicate,
            analysed=analysed,
        )

    async def _media(self, event: InboundEvent) -> MediaFile | None:
        """The file, fetched once. A file the provider refuses or one over the size limit is
        still listed (no bytes); a retryable provider error propagates so the task retries."""
        if event.media is None:
            return None
        mime = event.media.mime_type
        name = media_filename(event.provider_message_id, mime, event.media.filename)
        try:
            content = await self._port.download_media(event.media.media_id)
        except OwnerWhatsAppError as exc:
            if exc.retryable:
                raise
            log.warning("member_forward_media_refused", reason=str(exc))
            return MediaFile(name, mime, event.media.media_id, None, None)
        size = len(content.data)
        data = content.data if size <= MAX_ATTACHMENT_BYTES else None
        return MediaFile(name, mime, event.media.media_id, data, size)


def _refused(
    reason: ForwardRefusal,
    masked: str,
    event: InboundEvent,
    *,
    tenant_id: uuid.UUID | None = None,
) -> ForwardOutcome:
    log.info(
        "member_forward_refused",
        reason=reason.value,
        number=masked,
        kind=event.kind.value,
        tenant_id=str(tenant_id) if tenant_id else None,
    )
    return ForwardOutcome(stored=False, refusal=reason)


__all__ = [
    "MEMBER_FORWARD_TASK",
    "ForwardOutcome",
    "ForwardRefusal",
    "LinkView",
    "MediaFile",
    "MemberForwardService",
    "is_message",
    "link_refusal",
    "mask_number",
    "media_filename",
    "member_refusal",
    "thread_key_for",
    "to_normalized",
]
