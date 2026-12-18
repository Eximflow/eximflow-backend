"""Inbox read API and manual linking (BUILD_PROMPT §1.4 Inbox, §5)."""

from __future__ import annotations

import uuid
from typing import Any

from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.exceptions import NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.integration_constants import LinkStatus, MessageDirection, RiskFlag
from app.core.tenancy import TenantContext
from app.models.message import Message, MessageAttachment, MessageThread
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.cost_documents import CostDocumentRepository
from app.repositories.message import (
    MessageAttachmentRepository,
    MessageRepository,
    MessageThreadRepository,
)
from app.schemas.inbox import (
    AttachmentRead,
    CandidateReference,
    InboxFilter,
    MessageBody,
    MessageRead,
    RiskDetail,
    ThreadDetail,
    ThreadLink,
    ThreadSummary,
)
from app.schemas.pagination import Page

SUBJECT = "message_thread"


def _attachment(a: MessageAttachment) -> AttachmentRead:
    return AttachmentRead(
        id=a.id,
        message_id=a.message_id,
        filename=a.filename,
        mime_type=a.mime_type,
        size_bytes=a.size_bytes,
        sha256=a.sha256,
        stored=a.storage_key is not None,
        document_id=a.document_id,
        risk_reason=a.risk_reason,
    )


def _message(m: Message, attachments: list[AttachmentRead]) -> MessageRead:
    return MessageRead(
        id=m.id,
        direction=MessageDirection(m.direction),
        from_address=m.from_address,
        from_name=m.from_name,
        to=list(m.to_addresses),
        cc=list(m.cc_addresses),
        subject=m.subject,
        sent_at=m.sent_at,
        preview=m.preview,
        language=m.language,
        is_forwarded=m.is_forwarded,
        forwarded_by=m.forwarded_by,
        original_from=m.original_from,
        risk_flags=[RiskFlag(f) for f in m.risk_flags],
        attachments=attachments,
        sent_by_user_id=m.sent_by_user_id,
    )


def _risk(detail: dict[str, Any]) -> RiskDetail | None:
    try:
        flag = RiskFlag(str(detail.get("flag")))
    except ValueError:
        return None
    message_id = detail.get("message_id")
    return RiskDetail(
        flag=flag,
        label=copy.RISK[flag.value],
        detail=str(detail.get("detail") or ""),
        evidence=detail.get("evidence"),
        message_id=uuid.UUID(message_id) if isinstance(message_id, str) else None,
    )


def thread_summary(thread: MessageThread) -> ThreadSummary:
    """A conversation's summary with its read and archived state (a newer message makes an
    archived conversation come back and an read one unread, ADR 0097)."""
    last = thread.last_message_at
    archived = thread.archived_at is not None and (last is None or last <= thread.archived_at)
    unread = last is not None and (thread.read_at is None or thread.read_at < last)
    return ThreadSummary.model_validate(thread).model_copy(
        update={"archived": archived, "unread": unread}
    )


class InboxService:
    def __init__(
        self,
        ctx: TenantContext,
        threads: MessageThreadRepository,
        messages: MessageRepository,
        attachments: MessageAttachmentRepository,
        audit: AuditRepository,
        events: EventRepository,
        storage: ObjectStorage,
        *,
        cost_documents: CostDocumentRepository | None = None,
    ) -> None:
        self._ctx = ctx
        # Set for callers who may not see supplier-cost documents (ADR 0145): an attachment saved
        # as such a document doesn't link to it.
        self._cost_documents = cost_documents
        self._threads = threads
        self._messages = messages
        self._attachments = attachments
        self._audit = audit
        self._events = events
        self._storage = storage

    async def list_threads(
        self,
        *,
        filter: InboxFilter = InboxFilter.ALL,
        channel: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[ThreadSummary]:
        rows, next_cursor = await self._threads.search(
            needs_linking=filter is InboxFilter.NEEDS_LINKING,
            risky=filter is InboxFilter.RISK,
            channel=channel,
            cursor=cursor,
            limit=limit,
            assigned_to=self._ctx.actor_id if filter is InboxFilter.MINE else None,
            mine=filter is InboxFilter.MINE,
            unread=filter is InboxFilter.UNREAD,
            archived=filter is InboxFilter.ARCHIVED,
        )
        return Page(items=[thread_summary(t) for t in rows], next_cursor=next_cursor)

    async def get_thread(self, thread_id: uuid.UUID) -> ThreadDetail:
        thread = await self._require(thread_id)
        attachments: dict[uuid.UUID, list[AttachmentRead]] = {}
        rows = await self._attachments.for_thread(thread_id)
        hidden: set[uuid.UUID] = set()
        if self._cost_documents is not None:
            hidden = await self._cost_documents.cost_bearing(
                [a.document_id for a in rows if a.document_id is not None]
            )
        for a in rows:
            read = _attachment(a)
            if a.document_id is not None and a.document_id in hidden:
                read = read.model_copy(update={"document_id": None})
            attachments.setdefault(a.message_id, []).append(read)
        messages = [
            _message(m, attachments.get(m.id, []))
            for m in await self._messages.for_thread(thread_id)
        ]
        risks = [r for d in thread.risk_details if (r := _risk(d)) is not None]
        refs = [CandidateReference.model_validate(r) for r in thread.candidate_refs]
        return ThreadDetail.model_validate(
            {
                **thread_summary(thread).model_dump(),
                "risk_details": risks,
                "candidate_refs": refs,
                "messages": messages,
            }
        )

    async def message_body(self, message_id: uuid.UUID) -> MessageBody:
        message = await self._messages.get_by_id(message_id)
        if message is None:
            raise NotFoundError(copy.INBOX["message_not_found"])
        if message.body_text_key is None:
            return MessageBody(message_id=message_id, text="")
        try:
            raw = await self._storage.get(self._ctx, message.body_text_key)
        except NotFoundError:
            raise NotFoundError(copy.INBOX["body_missing"]) from None
        return MessageBody(message_id=message_id, text=raw.decode("utf-8", "replace"))

    async def link(
        self, thread_id: uuid.UUID, data: ThreadLink, *, expected_version: int | None = None
    ) -> ThreadSummary:
        thread = await self._require(thread_id, lock=True)
        if expected_version is not None:
            ensure_version(expected_version, thread.version)
        before = {
            "link_status": thread.link_status,
            "shipment_id": str(thread.shipment_id) if thread.shipment_id else None,
            "order_id": str(thread.order_id) if thread.order_id else None,
        }
        if data.ignore:
            thread.link_status = LinkStatus.IGNORED.value
            thread.shipment_id = thread.order_id = None
        else:
            shipment_ok, order_ok = await self._threads.link_targets_exist(
                data.shipment_id, data.order_id
            )
            if not shipment_ok or not order_ok:
                raise UnprocessableError(
                    copy.INBOX["link_target_missing"],
                    details={"code": "link_target_missing"},
                )
            thread.link_status = LinkStatus.LINKED.value
            thread.shipment_id = data.shipment_id
            thread.order_id = data.order_id
        thread.version += 1
        thread.linked_by = self._ctx.actor_id
        thread.linked_at = clock.now()
        await self._threads.flush()
        await self._threads.refresh(thread)
        after = {
            "link_status": thread.link_status,
            "shipment_id": str(thread.shipment_id) if thread.shipment_id else None,
            "order_id": str(thread.order_id) if thread.order_id else None,
        }
        changes = {k: {"from": before[k], "to": after[k]} for k in after if before[k] != after[k]}
        if changes:
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=thread.id,
                summary="Conversation marked as not needing a link"
                if data.ignore
                else "Conversation linked",
                changes=changes,
            )
            await self._events.append(
                self._ctx,
                type="inbox.thread_linked",
                subject_type=SUBJECT,
                subject_id=thread.id,
                payload=after,
            )
        return thread_summary(thread)

    async def _require(self, thread_id: uuid.UUID, *, lock: bool = False) -> MessageThread:
        thread = await (
            self._threads.get_locked(thread_id) if lock else self._threads.get(thread_id)
        )
        if thread is None:
            raise NotFoundError(
                copy.INBOX["thread_not_found"], context={"thread_id": str(thread_id)}
            )
        return thread
