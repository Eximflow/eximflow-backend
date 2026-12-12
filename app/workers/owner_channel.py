"""Owner channel on WhatsApp (#124): copy an inbound media file to object storage straight away,
before the provider's short-lived media URL expires (about 5 minutes). Idempotent (a file already
at its key is kept); provider hiccups are retried with backoff."""

from __future__ import annotations

import uuid

from pydantic import JsonValue, ValidationError

from app.clients.owner_whatsapp.base import InboundEvent, OwnerWhatsAppError
from app.clients.owner_whatsapp.factory import get_owner_whatsapp
from app.clients.queue.factory import get_task_queue
from app.clients.scanning.factory import get_virus_scanner
from app.clients.storage.factory import get_storage
from app.core import tenancy
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import MEDIA_COPY_TASK, OWNER_VOICE_NOTE_TASK
from app.db.session import SessionFactory
from app.services.ai_feature_service import AIFeatureGate
from app.services.owner_channel_inbound import copy_media
from app.services.owner_voice_notes import store_owner_voice_note
from app.workers.base import TenantTask
from app.workers.celery_app import celery_app
from app.workers.runner import run_async

log = get_logger("worker.owner_whatsapp")


class MediaRetryError(Exception):
    """A retryable provider error: Celery tries again."""


async def copy_media_body(media_id: str, key: str, mime_type: str) -> str:
    port = get_owner_whatsapp()
    if port is None:
        log.warning("owner_whatsapp_media_channel_off")
        return "skipped"
    try:
        return await copy_media(
            tenancy.current(), port, get_storage(), media_id=media_id, key=key, mime_type=mime_type
        )
    except OwnerWhatsAppError as exc:
        if exc.retryable:
            raise MediaRetryError(str(exc)) from exc
        log.warning("owner_whatsapp_media_refused", reason=str(exc))
        return "failed"


@celery_app.task(
    base=TenantTask,
    name=MEDIA_COPY_TASK,
    autoretry_for=(MediaRetryError,),
    retry_backoff=True,
    retry_backoff_max=60,
    max_retries=5,
)
def copy_owner_whatsapp_media(media_id: str, key: str, mime_type: str) -> str:
    return run_async(copy_media_body(media_id, key, mime_type))


# --- #1102 owner voice notes: store an audio message from a member's phone as a voice note.
class VoiceNoteRetryError(Exception):
    """A retryable provider error while fetching the audio: Celery tries again."""


async def store_voice_note_body(event: dict[str, JsonValue], membership_id: str) -> str:
    port = get_owner_whatsapp()
    if port is None:
        log.warning("owner_voice_note_channel_off")
        return "skipped"
    try:
        parsed = InboundEvent.model_validate(event)  # the webhook serialised every field
    except ValidationError:
        log.warning("owner_voice_note_unreadable")
        return "skipped"
    sessions = SessionFactory
    try:
        return await store_owner_voice_note(
            tenancy.current(),
            sessions,
            port=port,
            storage=get_storage(),
            scanner=get_virus_scanner(),
            queue=get_task_queue(),
            features=AIFeatureGate.on(sessions),
            event=parsed,
            membership_id=uuid.UUID(membership_id),
        )
    except OwnerWhatsAppError as exc:
        if exc.retryable:
            raise VoiceNoteRetryError(str(exc)) from exc
        log.warning("owner_voice_note_media_refused", reason=str(exc))
        return "refused"


@celery_app.task(
    base=TenantTask,
    name=OWNER_VOICE_NOTE_TASK,
    autoretry_for=(VoiceNoteRetryError,),
    retry_backoff=True,
    retry_backoff_max=60,
    max_retries=5,
)
def store_owner_whatsapp_voice_note(event: dict[str, JsonValue], membership_id: str) -> str:
    return run_async(store_voice_note_body(event, membership_id))
