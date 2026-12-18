"""Ingest one inbound email or WhatsApp message (BUILD_PROMPT §8.1 steps 1-2, §3.3).

Runs in the `ingest` worker, inside the tenant's context:

1. Load the stored webhook event and normalise the provider payload (fetching the full message
   when the event carries only an id, e.g. Outlook).
2. Fetch attachment bytes (bounded), store bodies and attachments in object storage under the
   tenant prefix; attachments are content-addressed by sha256. Composio hands files back as a
   file object (`{name, mimetype, s3url}`) that the port downloads with a timeout and a size cap
   (ADR 0108): Gmail `GMAIL_GET_ATTACHMENT`; WhatsApp `WHATSAPP_GET_MEDIA_INFO` (a short-lived
   media URL) then `WHATSAPP_DOWNLOAD_MEDIA`; Outlook lists them with
   `OUTLOOK_LIST_OUTLOOK_ATTACHMENTS` (the message itself leaves them out) and fetches each with
   `OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT`. The bytes, names and types are untrusted: stored under
   their hash, screened, never opened here.
3. In one tenant transaction: claim the (provider, provider message id) key - a replay stops here
   and changes nothing; find or create the thread; run the deterministic security screen against
   the tenant's party domains; extract candidate references; write the message and attachments;
   update the thread (participants, flags, hold, references, counters); record events (and an
   audit entry when a thread is held).

Linking to orders/shipments is NOT done here: candidate references are stored for the intake
workflow (a later wave). Nothing in this path sends anything or calls a model.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from app.clients.composio.base import (
    ComposioClient,
    ComposioRejectedError,
    ToolResult,
    Tools,
    find_remote_file,
)
from app.clients.storage.base import ObjectStorage
from app.core import channel_hold, clock
from app.core.constants import AuditAction
from app.core.ids import new_id
from app.core.integration_constants import (
    ConnectionStatus,
    IntegrationProvider,
    LinkStatus,
    MessageDirection,
    RiskFlag,
    ThreadChannel,
)
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.message import Message, MessageAttachment, MessageThread
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.imports import MasterDataLookupRepository
from app.repositories.integration import IntegrationConnectionRepository
from app.repositories.message import (
    MessageAttachmentRepository,
    MessageKeyRepository,
    MessageRepository,
    MessageThreadRepository,
)
from app.services.intake.html_text import preview
from app.services.intake.normalize import (
    AttachmentRef,
    NormalizedMessage,
    normalize,
    normalize_outlook,
    participants,
)
from app.services.intake.references import extract_references
from app.services.intake.screening import (
    AttachmentInfo,
    ScreenInput,
    ScreenResult,
    classify_attachment,
    domain_of,
    screen,
)

log = get_logger("intake")

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_ATTACHMENTS = 20
MAX_PARTICIPANTS = 50
MAX_CANDIDATE_REFS = 100
SUBJECT = "message_thread"


class IngestError(Exception):
    """The event can't be ingested (unreadable, unknown connection). Not retried."""


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    duplicate: bool
    message_id: uuid.UUID | None = None
    thread_id: uuid.UUID | None = None
    held: bool = False
    flags: tuple[RiskFlag, ...] = ()


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    ref: AttachmentRef
    sha256: str | None
    storage_key: str | None
    size: int | None


@dataclass
class _Prepared:
    msg: NormalizedMessage
    text_key: str | None
    html_key: str | None
    body_sha256: str | None
    attachments: list[StoredAttachment] = field(default_factory=list)


def _message_prefix(provider: str, provider_message_id: str) -> str:
    digest = hashlib.sha256(f"{provider}:{provider_message_id}".encode()).hexdigest()[:40]
    return f"messages/{provider}/{digest}"


def _decode_file(data: Mapping[str, Any]) -> bytes | None:
    """Bytes inlined as base64 under `data`, `content` or `file` (older tool results; current
    ones return a file object to download, see `find_remote_file`)."""
    for key in ("data", "content", "file", "content_bytes"):
        value = data.get(key)
        if isinstance(value, dict):
            nested = _decode_file(value)
            if nested is not None:
                return nested
        if isinstance(value, str) and value:
            try:
                decoded = base64.b64decode(
                    value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
                )
            except (binascii.Error, ValueError):
                continue
            if decoded:
                return decoded
    return None


def _response(result: ToolResult) -> Mapping[str, Any]:
    """A tool's payload, under `response_data` when the tool nests it there."""
    nested = result.data.get("response_data")
    return nested if isinstance(nested, dict) else result.data


def _outlook_attachment_refs(result: ToolResult) -> tuple[AttachmentRef, ...]:
    """`OUTLOOK_LIST_OUTLOOK_ATTACHMENTS` (minimal): metadata under `response_data.value`."""
    items = _response(result).get("value")
    refs: list[AttachmentRef] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        attachment_id, name = item.get("id"), item.get("name")
        if not isinstance(attachment_id, str) or not isinstance(name, str) or not name:
            continue
        size, mime = item.get("size"), item.get("contentType")
        refs.append(
            AttachmentRef(
                filename=name[:255],
                mime_type=mime if isinstance(mime, str) else None,
                size=size if isinstance(size, int) else None,
                provider_ref=attachment_id,
            )
        )
    return tuple(refs[:MAX_ATTACHMENTS])


class IntakeService:
    def __init__(
        self, sessions: SessionMaker, *, storage: ObjectStorage, composio: ComposioClient
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._composio = composio

    # ---------------------------------------------------------------- entry points

    async def ingest_event(
        self, ctx: TenantContext, *, event_key: str, connection_id: uuid.UUID
    ) -> IngestOutcome:
        raw = await self._storage.get(ctx, event_key)
        try:
            envelope = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IngestError("stored event is not JSON") from exc
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, dict):
            raise IngestError("event has no data")
        async with tenant_session(ctx, self._sessions) as s:
            connection = await IntegrationConnectionRepository(s).get(connection_id)
            if connection is None:
                raise IngestError("unknown connection")
            provider = IntegrationProvider(connection.provider)
            account_id = connection.composio_account_id
            active = connection.status != ConnectionStatus.DISCONNECTED.value
        if channel_hold.blocked(provider) or not active or account_id is None:
            return IngestOutcome(duplicate=False)
        msg = normalize(provider, data)
        return await self.ingest(ctx, msg, connection_id=connection_id, account_id=account_id)

    async def ingest(
        self,
        ctx: TenantContext,
        msg: NormalizedMessage,
        *,
        connection_id: uuid.UUID | None,
        account_id: str | None,
    ) -> IngestOutcome:
        if channel_hold.blocked(msg.provider):
            return IngestOutcome(duplicate=False)
        async with tenant_session(ctx, self._sessions) as s:
            key = await MessageKeyRepository(s).find(msg.provider.value, msg.provider_message_id)
            if key is not None:
                return IngestOutcome(duplicate=True, message_id=key.message_id)
        if msg.needs_fetch and account_id is not None:
            msg = await self._fetch_full(msg, account_id)
        prepared = await self._store(ctx, msg, account_id)
        return await self._record(ctx, prepared, connection_id=connection_id)

    # ---------------------------------------------------------------- provider fetches

    async def _fetch_full(self, msg: NormalizedMessage, account_id: str) -> NormalizedMessage:
        if msg.provider is not IntegrationProvider.OUTLOOK:
            return msg
        result = await self._composio.execute(
            Tools.OUTLOOK_GET_MESSAGE,
            account_id=account_id,
            arguments={"message_id": msg.provider_message_id},
        )
        if not result.successful:
            return msg
        body = _response(result)
        full = replace(normalize_outlook(body), needs_fetch=False)
        if full.attachments or body.get("hasAttachments") is not True:
            return full
        listed = await self._composio.execute(
            Tools.OUTLOOK_LIST_ATTACHMENTS,
            account_id=account_id,
            arguments={"message_id": full.provider_message_id, "response_detail": "minimal"},
        )
        if not listed.successful:
            return full
        return replace(full, attachments=_outlook_attachment_refs(listed))

    async def _fetch_attachment(
        self, msg: NormalizedMessage, ref: AttachmentRef, account_id: str | None
    ) -> bytes | None:
        if ref.content is not None:
            return ref.content
        if ref.provider_ref is None or account_id is None:
            return None
        # A refused fetch (gone, too large, blocked address) leaves the attachment listed but
        # not downloaded; an unavailable provider fails the task, which Celery retries.
        try:
            match msg.provider:
                case IntegrationProvider.GMAIL:
                    slug = Tools.GMAIL_GET_ATTACHMENT
                case IntegrationProvider.OUTLOOK:
                    slug = Tools.OUTLOOK_DOWNLOAD_ATTACHMENT
                case IntegrationProvider.WHATSAPP:
                    return await self._whatsapp_media(ref.provider_ref, account_id)
            result = await self._composio.execute(
                slug,
                account_id=account_id,
                arguments={
                    "message_id": msg.provider_message_id,
                    "attachment_id": ref.provider_ref,
                    "file_name": ref.filename,
                },
            )
            return await self._file_bytes(result)
        except ComposioRejectedError:
            return None

    async def _whatsapp_media(self, media_id: str, account_id: str) -> bytes | None:
        """Media id -> short-lived media URL (5 minutes) -> the file."""
        info = await self._composio.execute(
            Tools.WHATSAPP_GET_MEDIA_INFO, account_id=account_id, arguments={"media_id": media_id}
        )
        url = _response(info).get("url") if info.successful else None
        if not isinstance(url, str) or not url.startswith("https://"):
            return None
        result = await self._composio.execute(
            Tools.WHATSAPP_DOWNLOAD_MEDIA, account_id=account_id, arguments={"media_url": url}
        )
        return await self._file_bytes(result)

    async def _file_bytes(self, result: ToolResult) -> bytes | None:
        if not result.successful:
            return None
        file = find_remote_file(result.data)
        if file is None:
            return _decode_file(result.data)
        return await self._composio.download_file(file, max_bytes=MAX_ATTACHMENT_BYTES)

    # ---------------------------------------------------------------- storage

    async def _store(
        self, ctx: TenantContext, msg: NormalizedMessage, account_id: str | None
    ) -> _Prepared:
        prefix = _message_prefix(msg.provider.value, msg.provider_message_id)
        text_key = html_key = body_sha = None
        if msg.text:
            body = msg.text.encode()
            body_sha = hashlib.sha256(body).hexdigest()
            text_key = f"{prefix}/body.txt"
            await self._storage.put(ctx, text_key, body, "text/plain; charset=utf-8")
        if msg.html:
            html_key = f"{prefix}/body.html"
            await self._storage.put(ctx, html_key, msg.html.encode(), "text/html; charset=utf-8")
        prepared = _Prepared(msg, text_key, html_key, body_sha)
        for ref in msg.attachments[:MAX_ATTACHMENTS]:
            content = await self._fetch_attachment(msg, ref, account_id)
            if content is None or len(content) > MAX_ATTACHMENT_BYTES:
                prepared.attachments.append(StoredAttachment(ref, None, None, ref.size))
                continue
            digest = hashlib.sha256(content).hexdigest()
            key = f"attachments/{digest[:2]}/{digest}"
            await self._storage.put(ctx, key, content, ref.mime_type or "application/octet-stream")
            prepared.attachments.append(StoredAttachment(ref, digest, key, len(content)))
        return prepared

    # ---------------------------------------------------------------- database

    async def _record(
        self, ctx: TenantContext, p: _Prepared, *, connection_id: uuid.UUID | None
    ) -> IngestOutcome:
        msg = p.msg
        now = clock.now()
        message_id = new_id()
        async with tenant_session(ctx, self._sessions) as s:
            keys = MessageKeyRepository(s)
            if not await keys.claim(
                tenant_id=ctx.tenant_id,
                provider=msg.provider.value,
                provider_message_id=msg.provider_message_id,
                message_id=message_id,
                message_created_at=now,
            ):
                return IngestOutcome(duplicate=True)
            threads = MessageThreadRepository(s)
            thread = await threads.create_or_get(
                MessageThread(
                    id=new_id(),
                    tenant_id=ctx.tenant_id,
                    channel=msg.channel.value,
                    provider=msg.provider.value,
                    connection_id=connection_id,
                    external_thread_id=msg.external_thread_id,
                    subject=(msg.subject or "")[:500] or None,
                    participants=[],
                    link_status=LinkStatus.NEEDS_LINKING.value,
                )
            )
            if msg.sent_by_user_id is not None and thread.assigned_to is None:
                # --- #659 member WhatsApp: the member who brought it in handles it ("Mine").
                thread.assigned_to = msg.sent_by_user_id
                thread.assigned_at = now
            lookup = MasterDataLookupRepository(s)
            own = await IntegrationConnectionRepository(s).own_addresses()
            own_domains = sorted({d for a in own if (d := domain_of(a))})
            result = screen(
                ScreenInput(
                    sender_address=msg.from_address,
                    subject=msg.subject,
                    text=msg.text,
                    attachments=[AttachmentInfo(a.filename, a.mime_type) for a in msg.attachments],
                    known_domains=await lookup.party_email_domains(),
                    own_domains=own_domains,
                    original_sender_address=msg.original_from,
                )
            )
            flags = result.flags
            message = Message(
                id=message_id,
                created_at=now,
                tenant_id=ctx.tenant_id,
                thread_id=thread.id,
                connection_id=connection_id,
                channel=msg.channel.value,
                provider=msg.provider.value,
                direction=MessageDirection.INBOUND.value,
                provider_message_id=msg.provider_message_id,
                from_address=msg.from_address,
                from_name=(msg.from_name or "")[:200] or None,
                to_addresses=list(msg.to)[:MAX_PARTICIPANTS],
                cc_addresses=list(msg.cc)[:MAX_PARTICIPANTS],
                subject=(msg.subject or "")[:500] or None,
                sent_at=msg.sent_at,
                preview=preview(msg.text),
                body_text_key=p.text_key,
                body_html_key=p.html_key,
                body_sha256=p.body_sha256,
                language=msg.language,
                is_forwarded=msg.is_forwarded,
                forwarded_by=msg.forwarded_by,
                original_from=msg.original_from,
                headers=dict(msg.headers),
                risk_flags=[f.value for f in flags],
                attachment_count=len(p.attachments),
                sent_by_user_id=msg.sent_by_user_id,
            )
            await MessageRepository(s).add(message)
            attachments = MessageAttachmentRepository(s)
            for stored in p.attachments:
                verdict = classify_attachment(
                    AttachmentInfo(stored.ref.filename, stored.ref.mime_type)
                )
                await attachments.add(
                    MessageAttachment(
                        tenant_id=ctx.tenant_id,
                        message_id=message_id,
                        thread_id=thread.id,
                        filename=stored.ref.filename[:300],
                        mime_type=(stored.ref.mime_type or "")[:200] or None,
                        size_bytes=stored.size,
                        sha256=stored.sha256,
                        storage_key=stored.storage_key,
                        provider_ref=(stored.ref.provider_ref or "")[:500] or None,
                        risk_reason=verdict.reason if verdict else None,
                    )
                )
            was_held = thread.held
            await self._update_thread(thread, msg, message_id, result, now, lookup)
            await threads.flush()
            events = EventRepository(s)
            await events.append(
                ctx,
                type="inbox.message_received",
                subject_type=SUBJECT,
                subject_id=thread.id,
                payload={
                    "message_id": str(message_id),
                    "channel": msg.channel.value,
                    "risk_flags": [f.value for f in flags],
                },
            )
            if thread.held and not was_held:
                await events.append(
                    ctx,
                    type="inbox.thread_held",
                    subject_type=SUBJECT,
                    subject_id=thread.id,
                    payload={"reason": thread.hold_reason},
                )
                await AuditRepository(s).record(
                    ctx,
                    action=AuditAction.UPDATE,
                    subject_type=SUBJECT,
                    subject_id=thread.id,
                    summary="Conversation held for review",
                    changes={"held": {"from": False, "to": True}, "reason": thread.hold_reason},
                )
            return IngestOutcome(
                duplicate=False,
                message_id=message_id,
                thread_id=thread.id,
                held=thread.held,
                flags=tuple(flags),
            )

    async def _update_thread(
        self,
        thread: MessageThread,
        msg: NormalizedMessage,
        message_id: uuid.UUID,
        result: ScreenResult,
        now: datetime,
        lookup: MasterDataLookupRepository,
    ) -> None:
        people = list(dict.fromkeys([*thread.participants, *participants(msg)]))
        thread.participants = people[:MAX_PARTICIPANTS]
        if thread.subject is None and msg.subject:
            thread.subject = msg.subject[:500]
        new_flags = [f.value for f in result.flags if f.value not in thread.risk_flags]
        thread.risk_flags = [*thread.risk_flags, *new_flags]
        thread.risk_details = [
            *thread.risk_details,
            *(
                {
                    "flag": h.flag.value,
                    "detail": h.detail[:300],
                    "evidence": (h.evidence or "")[:200] or None,
                    "message_id": str(message_id),
                }
                for h in result.hits
            ),
        ][-50:]
        if result.hold and not thread.held:
            thread.held = True
            hold_reason = result.hold_reason
            thread.hold_reason = hold_reason.value if hold_reason is not None else None
        refs = _merge_refs(thread.candidate_refs, msg, message_id)
        thread.candidate_refs = refs
        thread.message_count += 1
        sent = msg.sent_at or now
        if thread.last_message_at is None or sent >= thread.last_message_at:
            thread.last_message_at = sent
            thread.last_message_preview = preview(msg.text, 280) or None
        # --- #659 member WhatsApp: the sender is our own member (or, for a forward, unknown), so a
        # party only ever comes from references (intake linking), never from the sender.
        if msg.channel is ThreadChannel.WHATSAPP_MEMBER:
            return
        if thread.party_id is None and RiskFlag.LOOKALIKE_DOMAIN not in result.flags:
            sender = (
                msg.original_from if msg.is_forwarded and msg.original_from else msg.from_address
            )
            if sender:
                domain = domain_of(sender)
                party = await lookup.party_for_domain(domain) if domain else None
                thread.party_id = party or await lookup.party_for_contact(sender)


def _merge_refs(
    existing: Sequence[Mapping[str, Any]], msg: NormalizedMessage, message_id: uuid.UUID
) -> list[dict[str, Any]]:
    out = [dict(r) for r in existing]
    seen = {(r.get("kind"), r.get("value")) for r in out}
    for ref in extract_references(msg.subject, msg.text):
        key = (ref.kind.value, ref.value)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "kind": ref.kind.value,
                "value": ref.value,
                "source": ref.source,
                "message_id": str(message_id),
            }
        )
    return out[:MAX_CANDIDATE_REFS]
