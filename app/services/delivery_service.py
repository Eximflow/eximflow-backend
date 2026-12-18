"""Durable sent keys and sending accounts for the Composio messaging adapter (ADR 0040).

Every method opens and commits its own short tenant transaction: the claim must be durable
before the provider is called, and the receipt as soon as it comes back, independently of the
dispatcher's transactions.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta

from app.clients.channels.base import AttachmentFile
from app.clients.messaging.base import ClaimState, SendClaim
from app.clients.storage.base import ObjectStorage
from app.core import channel_hold
from app.core.constants import ActorType, Channel, OutboundSendStatus
from app.core.integration_constants import IntegrationProvider
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.repositories.delivery import OutboundSendRepository, SendingConnectionRepository
from app.repositories.document import DocumentRepository

# Email goes out through Gmail first, then Outlook; WhatsApp through the WhatsApp number.
CHANNEL_PROVIDERS: dict[Channel, tuple[str, ...]] = {
    Channel.EMAIL: (IntegrationProvider.GMAIL.value, IntegrationProvider.OUTLOOK.value),
    Channel.WHATSAPP: (IntegrationProvider.WHATSAPP.value,),
}


def _ctx(tenant_id: uuid.UUID) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)


class SentKeyService:
    """`SentKeyStore` on Postgres (`outbound_sends`)."""

    def __init__(self, sessions: SessionMaker, *, stale_after: timedelta) -> None:
        self._sessions = sessions
        # A `sending` record older than this belongs to a worker that died mid-call (the outbox
        # lease: the dispatcher only re-claims an item after its lease ran out).
        self._stale_after = stale_after

    async def claim(
        self, tenant_id: uuid.UUID, idempotency_key: str, *, channel: Channel, now: datetime
    ) -> SendClaim:
        async with tenant_session(_ctx(tenant_id), self._sessions) as s:
            repo = OutboundSendRepository(s)
            row, created = await repo.get_or_create_locked(
                tenant_id=tenant_id, idempotency_key=idempotency_key, channel=channel, now=now
            )
            if created:
                return SendClaim(state=ClaimState.NEW)
            match OutboundSendStatus(row.status):
                case OutboundSendStatus.SENT:
                    return SendClaim(
                        state=ClaimState.SENT, provider_message_id=row.provider_message_id
                    )
                case OutboundSendStatus.UNCONFIRMED:
                    return SendClaim(state=ClaimState.UNCONFIRMED)
                case OutboundSendStatus.FAILED:
                    row.status = OutboundSendStatus.SENDING.value
                    row.attempts += 1
                    row.started_at = now
                    await repo.flush()
                    return SendClaim(state=ClaimState.NEW)
                case OutboundSendStatus.SENDING:
                    if row.started_at > now - self._stale_after:
                        return SendClaim(state=ClaimState.IN_FLIGHT)
                    # The call that claimed it never reported back: it may have been delivered.
                    row.status = OutboundSendStatus.UNCONFIRMED.value
                    row.last_error = "worker stopped during the provider call"
                    await repo.flush()
                    return SendClaim(state=ClaimState.UNCONFIRMED)

    async def record_sent(
        self,
        tenant_id: uuid.UUID,
        idempotency_key: str,
        *,
        provider: str | None,
        provider_message_id: str | None,
        connection_id: uuid.UUID | None,
        now: datetime,
    ) -> str:
        async with tenant_session(_ctx(tenant_id), self._sessions) as s:
            repo = OutboundSendRepository(s)
            row = await repo.by_key(idempotency_key, lock=True)
            assert row is not None, "record_sent without a claim"
            row.status = OutboundSendStatus.SENT.value
            row.provider = provider
            # Outlook answers 202 without an id: keep a stable reference of our own.
            row.provider_message_id = provider_message_id or f"{provider or 'sent'}:{row.id}"
            row.connection_id = connection_id
            row.sent_at = now
            row.last_error = None
            await repo.flush()
            return row.provider_message_id

    async def record_failed(
        self, tenant_id: uuid.UUID, idempotency_key: str, *, error: str, unconfirmed: bool
    ) -> None:
        async with tenant_session(_ctx(tenant_id), self._sessions) as s:
            repo = OutboundSendRepository(s)
            row = await repo.by_key(idempotency_key, lock=True)
            if row is None or row.status == OutboundSendStatus.SENT.value:
                return
            row.status = (
                OutboundSendStatus.UNCONFIRMED if unconfirmed else OutboundSendStatus.FAILED
            ).value
            row.last_error = error[:500]
            await repo.flush()


class SendingConnections:
    """`ConnectionPicker`: the tenant's active account for a channel."""

    def __init__(self, sessions: SessionMaker) -> None:
        self._sessions = sessions

    async def for_channel(self, tenant_id: uuid.UUID, channel: Channel) -> uuid.UUID | None:
        if channel_hold.blocked(channel):
            return None
        providers = CHANNEL_PROVIDERS.get(channel)
        if providers is None:
            return None
        async with tenant_session(_ctx(tenant_id), self._sessions) as s:
            connection = await SendingConnectionRepository(s).first_active(providers)
            return connection.id if connection is not None else None


def attachment_filename(name: str) -> str:
    """The name the recipient sees: printable, no path separators, at most 200 characters."""
    cleaned = "".join(c for c in name if c.isprintable() and c not in '\\/:*?"<>|').strip(" .")
    if len(cleaned) > 200:
        stem, dot, ext = cleaned.rpartition(".")
        cleaned = f"{stem[: 199 - len(ext)]}.{ext}" if dot and len(ext) <= 10 else cleaned[:200]
    return cleaned or "document"


class DocumentAttachments:
    """`AttachmentLoader` (ADR 0108): the bytes of a document an approved message attaches.

    The document id is the version that was approved, so a newer version uploaded meanwhile
    doesn't change what goes out. Archived documents are not sent (ADR 0094 refuses archiving
    while a queued message attaches one; this is the backstop), nor bytes whose hash no longer
    matches the stored one."""

    def __init__(self, sessions: SessionMaker, storage: ObjectStorage) -> None:
        self._sessions = sessions
        self._storage = storage

    async def __call__(self, ctx: TenantContext, document_id: uuid.UUID) -> AttachmentFile | None:
        scoped = _ctx(ctx.tenant_id)
        async with tenant_session(scoped, self._sessions) as s:
            doc = await DocumentRepository(s).get_doc(document_id)
            if doc is None or doc.archived_at is not None:
                return None
            key, sha256, mime_type = doc.storage_key, doc.sha256, doc.mime_type
            filename = attachment_filename(doc.original_filename)
        content = await self._storage.get(scoped, key)
        if hashlib.sha256(content).hexdigest() != sha256:
            return None
        return AttachmentFile(
            document_id=document_id, filename=filename, mime_type=mime_type, content=content
        )
