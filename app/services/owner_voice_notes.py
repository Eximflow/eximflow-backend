"""Owner WhatsApp voice notes (#1102): the production path into `store_incoming_note` (#127).

The inbound webhook (#124) queues `OWNER_VOICE_NOTE_TASK` for an audio message from a live,
verified, non-suspended link. The task downloads the media under the voice-note limits and stores
it with origin `owner_whatsapp`, recorded by the member. `store_incoming_note` validates it like an
upload (size, sniffed type, length, virus scan) and queues transcription only when the
`voice_notes` AI switch is on or shadow; with it off the note is stored untranscribed (the manual
twin: the member types or uploads a transcript later).

Idempotent on the provider message id: a marker object keyed by it holds the note id, so a task
redelivery or retry creates nothing new (the webhook's replay log already stops duplicate
deliveries). The webhook payload carries no length, so the duration is read from the file (Ogg
Opus, what WhatsApp sends) or estimated from its size.
"""

from __future__ import annotations

import hashlib
import struct
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.clients.owner_whatsapp.base import InboundEvent, OwnerWhatsApp
from app.clients.queue.base import TaskQueue
from app.clients.scanning.base import VirusScanner
from app.clients.storage.base import ObjectStorage
from app.core.exceptions import (
    FileRejectedError,
    PayloadTooLargeError,
    UnprocessableError,
    UnsupportedMediaTypeError,
)
from app.core.logging import get_logger
from app.core.owner_channel_constants import VoiceNoteOrigin
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.services.ai_feature_service import AIFeatureGate
from app.services.voice_service import (
    MAX_SECONDS,
    IncomingVoiceNote,
    store_incoming_note,
)

log = get_logger("owner_whatsapp.voice")

type Outcome = Literal["stored", "duplicate", "refused"]
# WhatsApp voice notes are Opus at 48 kHz; Ogg granule positions count samples at that rate.
_OPUS_RATE = 48_000
# Fallback when the length cannot be read: a typical 128 kbit/s stream.
_BYTES_PER_SECOND = 16_000
_MIN_SECONDS = Decimal("0.1")


def voice_marker_key(provider_message_id: str) -> str:
    digest = hashlib.sha256(provider_message_id.encode()).hexdigest()[:40]
    return f"owner-whatsapp/voice/{digest}.json"


def estimate_duration_seconds(data: bytes) -> Decimal:
    """Seconds of audio: exact for Ogg (last page's granule position / 48 kHz), else size-based.
    Always in (0, MAX_SECONDS] so the size limit, not a bad estimate, decides acceptance."""
    seconds: Decimal | None = None
    if data.startswith(b"OggS"):
        at = data.rfind(b"OggS")
        if at >= 0 and len(data) >= at + 14:
            (granule,) = struct.unpack_from("<q", data, at + 6)
            if granule > 0:
                seconds = Decimal(granule) / _OPUS_RATE
    if seconds is None:
        seconds = Decimal(len(data)) / _BYTES_PER_SECOND
    seconds = seconds.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return min(max(seconds, _MIN_SECONDS), MAX_SECONDS)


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
    propagates (the task retries); a file the voice-note rules refuse is logged and dropped."""
    if event.media is None:
        return "refused"
    marker = voice_marker_key(event.provider_message_id)
    if await storage.size(ctx, marker) is not None:
        return "duplicate"
    content = await port.download_media(event.media.media_id)
    try:
        note_id = await store_incoming_note(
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
            ),
        )
    except (
        PayloadTooLargeError,
        UnsupportedMediaTypeError,
        UnprocessableError,
        FileRejectedError,
    ) as exc:
        log.warning("owner_voice_note_refused", reason=type(exc).__name__)
        return "refused"
    await storage.put(ctx, marker, f'{{"voice_note_id": "{note_id}"}}'.encode(), "application/json")
    return "stored"


__all__ = ["estimate_duration_seconds", "store_owner_voice_note", "voice_marker_key"]
