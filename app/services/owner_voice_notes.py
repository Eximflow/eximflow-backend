"""Owner WhatsApp voice notes (#1102): the production path into `store_incoming_note` (#127).

The inbound webhook (#124) queues `OWNER_VOICE_NOTE_TASK` for an audio message from a live,
verified, non-suspended link. The task downloads the media under the voice-note limits and stores
it with origin `owner_whatsapp`, recorded by the member. `store_incoming_note` validates it like an
upload (size, sniffed type, length, virus scan) and queues transcription only when the
`voice_notes` AI switch is on or shadow; with it off the note is stored untranscribed (the manual
twin: the member types or uploads a transcript later).

Idempotent on the provider message id: the note id is derived from it, so a redelivery (even
after a crash between steps) can only hit the same primary key and creates nothing new. The webhook payload carries no length, so the duration is read from the file (Ogg
Opus, what WhatsApp sends) or estimated from its size.
"""

from __future__ import annotations

import struct
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy.exc import IntegrityError

from app.clients.owner_whatsapp.base import InboundEvent, OwnerWhatsApp
from app.clients.queue.base import TaskQueue
from app.clients.scanning.base import VirusScanner
from app.clients.storage.base import ObjectStorage
from app.core import clock
from app.core.exceptions import (
    FileRejectedError,
    PayloadTooLargeError,
    UnprocessableError,
    UnsupportedMediaTypeError,
)
from app.core.logging import get_logger
from app.core.owner_channel_constants import VoiceNoteOrigin
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.owner_channel import OwnerChannelDirectory, UserChannelRepository
from app.repositories.voice_note import VoiceNoteRepository
from app.services.ai_feature_service import AIFeatureGate
from app.services.voice_service import (
    IncomingVoiceNote,
    store_incoming_note,
)

log = get_logger("owner_whatsapp.voice")

type Outcome = Literal["stored", "duplicate", "refused", "dropped"]
# WhatsApp voice notes are Opus at 48 kHz; Ogg granule positions count samples at that rate.
_OPUS_RATE = 48_000
# Fallback when the length cannot be read: a typical 128 kbit/s stream.
_BYTES_PER_SECOND = 16_000
_MIN_BYTES_PER_SECOND = 200
_MIN_SECONDS = Decimal("0.1")
_NAMESPACE = uuid.UUID("6f1d7a52-3c0e-4f43-9a55-0c9e1b1102aa")


def voice_note_id(tenant_id: uuid.UUID, provider_message_id: str) -> uuid.UUID:
    """The note's id, derived from the provider message id: a redelivery can only hit the same
    primary key, so a second note is impossible even after a crash between steps."""
    return uuid.uuid5(_NAMESPACE, f"{tenant_id}:{provider_message_id}")


def _ogg_page_at(data: bytes, at: int) -> bool:
    """A real Ogg page header: capture pattern, version 0, enough bytes for the granule."""
    return len(data) >= at + 14 and data[at : at + 4] == b"OggS" and data[at + 4] == 0


def _ogg_seconds(data: bytes) -> Decimal | None:
    """The last page's granule position / 48 kHz. Walks back past "OggS" bytes that are audio
    data (version byte must be 0); a granule that is not plausible for the file size (<= 0, or
    more than the bytes allow at 200 bytes/s, far below any Opus stream) is ignored."""
    at = data.rfind(b"OggS")
    while at >= 0 and not _ogg_page_at(data, at):
        at = data.rfind(b"OggS", 0, at)
    if at < 0:
        return None
    (granule,) = struct.unpack_from("<q", data, at + 6)
    if granule <= 0:
        return None
    seconds = Decimal(granule) / _OPUS_RATE
    return seconds if seconds <= Decimal(len(data)) / _MIN_BYTES_PER_SECOND + 1 else None


def estimate_duration_seconds(data: bytes) -> Decimal:
    """Seconds of audio: from the last Ogg page's granule position when it is plausible, else
    size-based. Floor 0.1; no upper cap, so `store_incoming_note` refuses a too-long file."""
    by_size = Decimal(len(data)) / _BYTES_PER_SECOND
    seconds = _ogg_seconds(data) if data.startswith(b"OggS") else None
    seconds = by_size if seconds is None else seconds
    return max(seconds.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP), _MIN_SECONDS)


async def _still_allowed(
    ctx: TenantContext, sessions: SessionMaker, event: InboundEvent, membership_id: uuid.UUID
) -> bool:
    """The link is still live, verified, not suspended and on this workspace, and the member is
    still an active member (the same checks the member-forward task makes)."""
    now = clock.now()
    async with system_session(sessions) as s:
        link = await UserChannelRepository(s).verified_by_address(event.from_number)
        if (
            link is None
            or link.active_tenant_id != ctx.tenant_id
            or (link.suspended_until is not None and link.suspended_until > now)
        ):
            return False
        user_id = link.user_id
    async with tenant_session(ctx, sessions) as t:
        return await OwnerChannelDirectory(t).active_membership(user_id) == membership_id


async def store_owner_voice_note(
    ctx: TenantContext,
    sessions: SessionMaker,
    *,
    port: OwnerWhatsApp,
    storage: ObjectStorage,
    scanner: VirusScanner,
    queue: TaskQueue,
    features: AIFeatureGate,
    event: InboundEvent,
    membership_id: uuid.UUID,
) -> Outcome:
    """Download the audio and store it as the member's voice note. A retryable provider error
    propagates (the task retries); a file the voice-note rules refuse (type, size, length, scan)
    is logged and dropped; a link or membership that is no longer live drops it too."""
    if event.media is None:
        return "refused"
    if not await _still_allowed(ctx, sessions, event, membership_id):
        log.warning(
            "owner_voice_note_dropped",
            tenant_id=str(ctx.tenant_id),
            membership_id=str(membership_id),
        )
        return "dropped"
    note_id = voice_note_id(ctx.tenant_id, event.provider_message_id)
    async with tenant_session(ctx, sessions) as t:
        if await VoiceNoteRepository(t).get_note(note_id) is not None:
            return "duplicate"
    content = await port.download_media(event.media.media_id)
    try:
        await store_incoming_note(
            ctx,
            sessions,
            storage,
            scanner,
            queue,
            features,
            IncomingVoiceNote(
                data=content.data,
                duration_seconds=estimate_duration_seconds(content.data),
                origin=VoiceNoteOrigin.OWNER_WHATSAPP,
                recorded_by_membership_id=membership_id,
                note_id=note_id,
            ),
        )
    except IntegrityError:
        return "duplicate"  # a concurrent delivery won the insert
    except (
        PayloadTooLargeError,
        UnsupportedMediaTypeError,
        UnprocessableError,
        FileRejectedError,
    ) as exc:
        log.warning("owner_voice_note_refused", reason=type(exc).__name__)
        return "refused"
    return "stored"


__all__ = ["estimate_duration_seconds", "store_owner_voice_note", "voice_note_id"]
