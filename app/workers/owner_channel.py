"""Owner channel on WhatsApp (#124): copy an inbound media file to object storage straight away,
before the provider's short-lived media URL expires (about 5 minutes). Idempotent (a file already
at its key is kept); provider hiccups are retried with backoff."""

from __future__ import annotations

from app.clients.owner_whatsapp.base import OwnerWhatsAppError
from app.clients.owner_whatsapp.factory import get_owner_whatsapp
from app.clients.storage.factory import get_storage
from app.core import channel_hold, tenancy
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import MEDIA_COPY_TASK
from app.services.owner_channel_inbound import copy_media
from app.workers.base import TenantTask
from app.workers.celery_app import celery_app
from app.workers.runner import run_async

log = get_logger("worker.owner_whatsapp")


class MediaRetryError(Exception):
    """A retryable provider error: Celery tries again."""


async def copy_media_body(media_id: str, key: str, mime_type: str) -> str:
    if channel_hold.blocked("whatsapp"):
        return "ignored"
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
