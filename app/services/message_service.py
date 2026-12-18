"""Messages from any record (MSG-01) and the communication log (SHP-03l, PTY-03j); ADR 0096.

The composer is the manual twin of every automation that drafts a message (Smart inbox replies,
Follow-ups, buyer updates, collection reminders). Hard rules 2-4 hold the same way:

- recipients are a party and its contacts by id, checked against master data here (422 when a
  contact isn't the party's) and again by the approval and the dispatcher; text never names one;
- the person sending is the approval: `ApprovalService.record_person_send` records an approval
  decided by them, refuses a first contact they didn't confirm and anything the outbound scanner
  finds, and queues the outbox item behind the undo window (or until `send_at`);
- nothing is sent from here: the outbox dispatcher sends it, re-checking recipients and text.

WhatsApp follows its own rules: one contact per message; outside the 24-hour window after the
contact's last message only a template WhatsApp approved; one file per message, only inside the
window, of a type WhatsApp takes, with the body as its caption (ADR 0108).
"""

from __future__ import annotations

import builtins
import uuid
from datetime import datetime, timedelta
from typing import Any

from app.core import channel_hold, clock, copy
from app.core.approval_constants import ActionType
from app.core.constants import AuditAction, Channel, OutboxStatus
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    UnprocessableError,
    ValidationFailedError,
)
from app.core.message_constants import (
    MAX_ATTACHMENT_BYTES,
    MAX_SCHEDULE_DAYS,
    WHATSAPP_CAPTION_MAX,
    WHATSAPP_MEDIA,
    WHATSAPP_WINDOW,
    LogDirection,
    MessageChannel,
    OutboundStatus,
)
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.document import Document
from app.models.message import MessageThread
from app.models.messaging import OutboundMessage
from app.models.party import Contact, Party
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.document import DocumentRepository
from app.repositories.messaging import (
    OutboundMessageRepository,
    ReceivedRow,
    SentRow,
    generated_document_ids,
    out_of_date_documents,
    sent_filter,
    thread_filter,
)
from app.repositories.party import ContactRepository, PartyRepository
from app.schemas.approval import ContactRef, PersonSendCreate, Reasoning
from app.schemas.auth import CurrentUser
from app.schemas.messaging import (
    AttachmentRef,
    CommunicationEntry,
    CommunicationLog,
    LogAttachment,
    MessageCreate,
    OutboundMessageRead,
)
from app.services.approval_service import ApprovalService
from app.services.invoice_tax.send_gate import EInvoiceSendGate
from app.services.message_template_service import MessageTemplateService
from app.services.messaging import merge
from app.services.subject_access import SubjectAccess

PREVIEW = 280


def outbound_status(row: SentRow, now: datetime) -> OutboundStatus:
    status = row.outbox_status
    if status == OutboxStatus.SENT.value:
        return OutboundStatus.SENT
    if status == OutboxStatus.FAILED.value:
        return OutboundStatus.FAILED
    if status == OutboxStatus.CANCELLED.value:
        return OutboundStatus.CANCELLED
    if status == OutboxStatus.DISPATCHING.value:
        return OutboundStatus.SENDING
    send_at = row.message.send_at
    if send_at is not None and send_at > now:
        return OutboundStatus.SCHEDULED
    return OutboundStatus.QUEUED


class MessageService:
    def __init__(
        self,
        ctx: TenantContext,
        actor: CurrentUser,
        access: SubjectAccess,
        approvals: ApprovalService,
        templates: MessageTemplateService,
        messages: OutboundMessageRepository,
        parties: PartyRepository,
        contacts: ContactRepository,
        documents: DocumentRepository,
        audit: AuditRepository,
        events: EventRepository,
    ) -> None:
        self._ctx = ctx
        self._actor = actor
        self._access = access
        self._approvals = approvals
        self._templates = templates
        self._messages = messages
        self._parties = parties
        self._contacts = contacts
        self._documents = documents
        self._audit = audit
        self._events = events

    # ================================================================ send (MSG-01)

    async def send(
        self,
        data: MessageCreate,
        *,
        thread: MessageThread | None = None,
        inbound_excerpts: builtins.list[str] | None = None,
    ) -> OutboundMessageRead:
        channel_hold.require_available(data.channel)
        subject = await self._access.require(data.subject_type, data.subject_id, write=True)
        party, contacts = await self._recipients(data)
        channel = data.channel
        now = clock.now()
        self._check_send_at(data.send_at, now)
        template = (
            await self._templates.get_for_send(data.template_id) if data.template_id else None
        )
        if template is not None and template.channel != channel.value:
            raise ValidationFailedError(
                copy.MESSAGES["template_channel"].format(channel=template.channel),
                details={"field": "template_id"},
            )
        rendered = (
            await self._templates.render_row(
                template, data.subject_type, data.subject_id, contacts[0]
            )
            if template is not None
            else None
        )
        body = data.body if data.body is not None else (rendered.body if rendered else None)
        subject_line = (
            data.subject
            if "subject" in data.model_fields_set
            else (rendered.subject if rendered else None)
        )
        if not body:
            raise ValidationFailedError(copy.MESSAGES["body_required"], details={"field": "body"})
        missing = sorted(
            {
                *(rendered.missing if rendered and data.body is None else []),
                *(
                    ["body"]
                    if merge.has_missing_marker(body)
                    and (rendered is None or data.body is not None)
                    else []
                ),
            }
        )
        if merge.has_missing_marker(subject_line):
            missing = sorted({*missing, "subject"})
        if missing:
            raise UnprocessableError(
                copy.MESSAGES["missing_fields"].format(fields=", ".join(missing)),
                details={"code": "missing_merge_fields", "fields": missing},
            )
        whatsapp_template: dict[str, Any] | None = None
        if channel is MessageChannel.WHATSAPP:
            if len(data.document_ids) > 1:
                raise ValidationFailedError(
                    copy.MESSAGES["whatsapp_one_file"],
                    details={"code": "whatsapp_one_file", "field": "document_ids"},
                )
            if subject_line:
                raise ValidationFailedError(
                    copy.MESSAGES["whatsapp_no_subject"], details={"field": "subject"}
                )
            whatsapp_template = await self._whatsapp_window(
                contacts[0], rendered, with_file=bool(data.document_ids)
            )
            if whatsapp_template is not None and rendered is not None and body != rendered.body:
                raise ValidationFailedError(
                    "Outside the WhatsApp reply window, use the approved template without edits.",
                    details={"code": "whatsapp_template_edited", "field": "body"},
                )
        attachments = await self._attachments(data.document_ids)
        # An invoice in scope of e-invoicing leaves only with its reference (#496, ADR 0453):
        # checked before the approval and the outbox item exist.
        await EInvoiceSendGate(self._documents.db).require_documents([d.id for d in attachments])
        out_of_date_ids = await self._out_of_date_ids(attachments)  # --- #681 reissue
        if channel is MessageChannel.WHATSAPP and attachments:
            self._check_whatsapp_file(attachments[0], body)
        record = subject.label
        summary = copy.MESSAGES["summary_record"].format(
            channel=copy.MESSAGES[f"channel_{channel.value}"],
            party=party.display_name or party.legal_name,
            record=record,
        )
        payload: dict[str, Any] = {
            "subject": subject_line if channel is MessageChannel.EMAIL else None,
            "body": body,
            "attachments": [str(d.id) for d in attachments],
            # --- #681 reissue: what the approver should know about the files
            "out_of_date_document_ids": [str(i) for i in out_of_date_ids],
        }
        if whatsapp_template is not None:
            payload["whatsapp_template"] = whatsapp_template
        if thread is not None and channel is MessageChannel.EMAIL:
            payload["in_thread"] = {
                "connection_id": str(thread.connection_id) if thread.connection_id else None,
                "external_thread_id": thread.external_thread_id,
            }
        names = ", ".join(c.name for c in contacts)
        if data.subject_type == SubjectType.LETTER_OF_CREDIT:
            pending = await self._messages.pending_lc(data.subject_id, party.id, channel.value)
            for prior in pending:
                if (
                    prior.subject == payload["subject"]
                    and prior.body == body
                    and set(prior.contact_ids) == set(data.contact_ids)
                    and set(prior.attachments) == set(data.document_ids)
                    and prior.send_at == data.send_at
                    and prior.template_id == data.template_id
                ):
                    if prior.id != data.acknowledged_message_id:
                        raise ConflictError(
                            "An identical message is pending. Review it before sending another.",
                            details={"code": "lc_message_pending"},
                        )
                    break
        outcome = await self._approvals.record_person_send(
            PersonSendCreate(
                action_type=ActionType.SEND_DOCUMENT if attachments else ActionType.SEND_MESSAGE,
                summary=summary[:300],
                subject_type=data.subject_type.value,
                subject_id=data.subject_id,
                channel=Channel(channel.value),
                recipient_party_id=party.id,
                recipient_contact_ids=[c.id for c in contacts],
                payload=payload,
                reasoning=Reasoning(
                    trigger=copy.MESSAGES["trigger"].format(name=self._actor.email, record=record)[
                        :2000
                    ],
                    reasoning=copy.MESSAGES["reasoning"],
                    if_approved=copy.MESSAGES["if_approved"].format(contacts=names)[:2000],
                ),
                inbound_excerpts=[e[:4000] for e in (inbound_excerpts or [])][:5],
            ),
            self._actor,
            confirm_first_contact=data.confirm_first_contact,
            send_at=data.send_at,
        )
        message = await self._messages.add(
            OutboundMessage(
                tenant_id=self._ctx.tenant_id,
                subject_type=data.subject_type.value,
                subject_id=data.subject_id,
                channel=channel.value,
                party_id=party.id,
                contact_ids=[c.id for c in contacts],
                subject=payload["subject"],
                body=body,
                preview=" ".join(body.split())[:PREVIEW],
                attachments=[d.id for d in attachments],
                out_of_date_document_ids=out_of_date_ids,  # --- #681 reissue
                template_id=template.id if template else None,
                whatsapp_template_name=whatsapp_template["name"] if whatsapp_template else None,
                thread_id=thread.id if thread else None,
                approval_id=outcome.approval.id,
                outbox_item_id=outcome.outbox_item_id,
                send_at=data.send_at,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        line = copy.MESSAGES["queued"].format(party=party.display_name or party.legal_name)
        await self._audit.record(
            self._ctx,
            action=AuditAction.SEND,
            subject_type=data.subject_type.value,
            subject_id=data.subject_id,
            summary=line[:500],
            changes={
                "message": {"from": None, "to": str(message.id)},
                "recipients": {"from": None, "to": [str(c.id) for c in contacts]},
            },
        )
        await self._events.append(
            self._ctx,
            type="message.queued",
            subject_type=data.subject_type.value,
            subject_id=data.subject_id,
            payload={
                "message_id": str(message.id),
                "channel": channel.value,
                "party_id": str(party.id),
                "attachments": len(attachments),
                "outbox_item_id": str(outcome.outbox_item_id),
                "line": line,
            },
        )
        row = await self._messages.get_row(message.id)
        assert row is not None
        return await self._read(
            row, now=clock.now(), party=party, contacts=contacts, docs=attachments
        )

    async def _recipients(self, data: MessageCreate) -> tuple[Party, builtins.list[Contact]]:
        """Recipients from master data only (hard rule 3): a live party and its own contacts,
        each with an address on the channel."""
        party = await self._parties.get_live(data.party_id)
        if party is None or not party.is_active:
            raise ValidationFailedError(
                copy.MESSAGES["party_missing"],
                details={"code": "recipient_not_found", "field": "party_id"},
            )
        if data.channel is MessageChannel.WHATSAPP and len(data.contact_ids) != 1:
            raise ValidationFailedError(
                copy.MESSAGES["whatsapp_one"], details={"field": "contact_ids"}
            )
        contacts: builtins.list[Contact] = []
        for contact_id in data.contact_ids:
            contact = await self._contacts.get_for_party(party.id, contact_id)
            if contact is None:
                raise ValidationFailedError(
                    copy.MESSAGES["contact_missing"].format(
                        party=party.display_name or party.legal_name
                    ),
                    details={
                        "code": "recipient_not_found",
                        "field": "contact_ids",
                        "contact_id": str(contact_id),
                    },
                )
            address = contact.email if data.channel is MessageChannel.EMAIL else contact.whatsapp
            if not address:
                raise ValidationFailedError(
                    copy.MESSAGES["no_address"].format(
                        name=contact.name,
                        channel="an email address"
                        if data.channel is MessageChannel.EMAIL
                        else "a WhatsApp number",
                    ),
                    details={"code": "recipient_no_address", "contact_id": str(contact.id)},
                )
            contacts.append(contact)
        return party, contacts

    @staticmethod
    def _check_send_at(send_at: datetime | None, now: datetime) -> None:
        if send_at is None:
            return
        if send_at <= now:
            raise ValidationFailedError(copy.MESSAGES["send_at_past"], details={"field": "send_at"})
        if send_at > now + timedelta(days=MAX_SCHEDULE_DAYS):
            raise ValidationFailedError(
                copy.MESSAGES["send_at_far"].format(days=MAX_SCHEDULE_DAYS),
                details={"field": "send_at"},
            )

    async def _whatsapp_window(
        self, contact: Contact, rendered: Any, *, with_file: bool
    ) -> dict[str, Any] | None:
        """Inside the 24-hour window: free text or a file. Outside: only a template WhatsApp
        approved, which can't carry our file."""
        assert contact.whatsapp is not None
        last = await self._messages.last_whatsapp_from(contact.whatsapp)
        if last is not None and last >= clock.now() - WHATSAPP_WINDOW:
            return None
        if with_file:
            raise ConflictError(
                copy.MESSAGES["whatsapp_window_file"].format(name=contact.name),
                details={"code": "whatsapp_window_closed"},
            )
        approved = rendered.whatsapp_template if rendered is not None else None
        if approved is None:
            raise ConflictError(
                copy.MESSAGES["whatsapp_window"].format(name=contact.name),
                details={"code": "whatsapp_window_closed"},
            )
        return {
            "name": approved.name,
            "language": approved.language,
            "parameters": list(approved.parameters),
        }

    @staticmethod
    def _check_whatsapp_file(doc: Document, body: str) -> None:
        """A type WhatsApp takes, within its size for that type; the body becomes the caption."""
        name = copy.DOCUMENT_TYPES.get(doc.document_type_code, doc.original_filename)
        media = WHATSAPP_MEDIA.get(doc.mime_type.split(";", 1)[0].strip().lower())
        if media is None:
            raise ValidationFailedError(
                copy.MESSAGES["whatsapp_file_type"].format(name=name),
                details={"code": "whatsapp_file_type", "field": "document_ids"},
            )
        if doc.size_bytes > media[1]:
            raise ValidationFailedError(
                copy.MESSAGES["whatsapp_file_too_large"].format(
                    name=name, limit_mb=media[1] // 10**6
                ),
                details={"code": "whatsapp_file_too_large", "field": "document_ids"},
            )
        if len(body) > WHATSAPP_CAPTION_MAX:
            raise ValidationFailedError(
                copy.MESSAGES["whatsapp_caption"].format(limit=f"{WHATSAPP_CAPTION_MAX:,}"),
                details={"code": "whatsapp_caption_too_long", "field": "body"},
            )

    # --- #681 reissue (ADR 0711)
    async def _out_of_date_ids(
        self, attachments: builtins.list[Document]
    ) -> builtins.list[uuid.UUID]:
        """The attached documents whose generated document is out of date right now, then the
        items behind an attached merged document-set file."""
        ids = [d.id for d in attachments]
        flagged = await out_of_date_documents(self._documents.db, ids)
        return [i for i in ids if i in flagged] + sorted(flagged - set(ids), key=str)

    # --- end #681 reissue

    async def _attachments(self, ids: builtins.list[uuid.UUID]) -> builtins.list[Document]:
        """Documents the sender may read, current and not archived, within the size limit.
        "May read" is the record framework's check: the document's own record access and, for
        a document that shows supplier costs, cost visibility (403 `costs_hidden`, ADR 0025)."""
        docs: builtins.list[Document] = []
        for document_id in ids:
            self._access.require_kind(SubjectType.DOCUMENT)
            doc = await self._documents.get_doc(document_id)
            if doc is None:
                raise ValidationFailedError(
                    copy.MESSAGES["attachment_missing"],
                    details={"field": "document_ids", "document_id": str(document_id)},
                )
            await self._access.require(SubjectType.DOCUMENT, doc.id)
            name = copy.DOCUMENT_TYPES.get(doc.document_type_code, doc.original_filename)
            if doc.archived_at is not None:
                raise ConflictError(
                    copy.MESSAGES["attachment_archived"].format(name=name),
                    details={"code": "attachment_archived", "document_id": str(doc.id)},
                )
            if not doc.is_current:
                raise ConflictError(
                    copy.MESSAGES["attachment_superseded"].format(name=name),
                    details={"code": "attachment_superseded", "document_id": str(doc.id)},
                )
            docs.append(doc)
        if sum(d.size_bytes for d in docs) > MAX_ATTACHMENT_BYTES:
            raise ValidationFailedError(
                copy.MESSAGES["attachments_too_large"].format(
                    limit_mb=MAX_ATTACHMENT_BYTES // 2**20
                ),
                details={"field": "document_ids"},
            )
        return docs

    # ================================================================ log (SHP-03l, PTY-03j)

    async def log(
        self,
        subject_type: SubjectType,
        subject_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int | None,
    ) -> CommunicationLog:
        await self._access.require(subject_type, subject_id)
        size = clamp_limit(limit)
        after: tuple[datetime, uuid.UUID] | None = None
        if cursor is not None:
            at, last_id = decode_cursor(cursor, arity=2)
            if not isinstance(at, datetime) or not isinstance(last_id, uuid.UUID):
                raise BadRequestError(copy.MESSAGES["bad_cursor"])
            after = (at, last_id)
        sent = await self._messages.sent_for(
            sent_filter(subject_type, subject_id), after=after, limit=size + 1
        )
        threads = thread_filter(subject_type, subject_id)
        received = (
            await self._messages.received_for(threads, after=after, limit=size + 1)
            if threads is not None
            else []
        )
        now = clock.now()
        names = await self._messages.contact_names([c for r in sent for c in r.message.contact_ids])
        generated = await generated_document_ids(
            self._documents.db, [d for r in sent for d in r.message.attachments]
        )
        entries: builtins.list[CommunicationEntry] = [
            *[self._sent_entry(r, now, names, generated) for r in sent],
            *[self._received_entry(r) for r in received],
        ]
        entries.sort(key=lambda e: (e.at, e.id), reverse=True)
        page = entries[:size]
        next_cursor = encode_cursor((page[-1].at, page[-1].id)) if len(entries) > size else None
        return CommunicationLog(items=page, next_cursor=next_cursor)

    @staticmethod
    def _sent_entry(
        row: SentRow, now: datetime, names: dict[uuid.UUID, str], generated: set[uuid.UUID]
    ) -> CommunicationEntry:
        m = row.message
        status = outbound_status(row, now)
        return CommunicationEntry(
            direction=LogDirection.OUTBOUND,
            id=m.id,
            at=m.created_at,
            channel=MessageChannel(m.channel),
            party_id=m.party_id,
            subject=m.subject,
            preview=m.preview,
            status=status,
            status_label=copy.MESSAGE_STATUS_LABELS[status.value],
            thread_id=m.thread_id,
            attachment_count=len(m.attachments),
            attachments=[
                LogAttachment(
                    document_id=d,
                    out_of_date_when_sent=(d in m.out_of_date_document_ids)
                    if d in generated
                    else None,
                )
                for d in m.attachments
            ],
            sent_by=m.created_by,
            contacts=[ContactRef(id=c, name=names.get(c)) for c in m.contact_ids],
            outbox_item_id=m.outbox_item_id,
        )

    @staticmethod
    def _received_entry(row: ReceivedRow) -> CommunicationEntry:
        m, t = row.message, row.thread
        return CommunicationEntry(
            direction=LogDirection.INBOUND,
            id=m.id,
            at=m.sent_at or m.created_at,
            channel=MessageChannel(m.channel),
            party_id=t.party_id,
            subject=m.subject,
            preview=m.preview,
            status=None,
            status_label=copy.MESSAGE_STATUS_LABELS["received"],
            thread_id=t.id,
            attachment_count=m.attachment_count,
            from_address=m.from_address,
            from_name=m.from_name,
        )

    async def _read(
        self,
        row: SentRow,
        *,
        now: datetime,
        party: Party,
        contacts: builtins.list[Contact],
        docs: builtins.list[Document],
    ) -> OutboundMessageRead:
        m = row.message
        status = outbound_status(row, now)
        undo_until = (
            row.not_before
            if row.outbox_status == OutboxStatus.PENDING.value
            and row.not_before is not None
            and row.not_before > now
            else None
        )
        return OutboundMessageRead(
            id=m.id,
            subject_type=SubjectType(m.subject_type),
            subject_id=m.subject_id,
            channel=MessageChannel(m.channel),
            party_id=m.party_id,
            party_name=party.display_name or party.legal_name,
            contacts=[ContactRef(id=c.id, name=c.name) for c in contacts],
            subject=m.subject,
            body=m.body,
            attachments=[
                AttachmentRef(
                    document_id=d.id,
                    document_type_code=d.document_type_code,
                    filename=d.original_filename,
                    out_of_date=d.id in m.out_of_date_document_ids,  # --- #681 reissue
                )
                for d in docs
            ],
            template_id=m.template_id,
            whatsapp_template_name=m.whatsapp_template_name,
            thread_id=m.thread_id,
            status=status,
            status_label=copy.MESSAGE_STATUS_LABELS[status.value],
            send_at=m.send_at,
            undo_until=undo_until,
            sent_at=row.sent_at,
            error=copy.OUTBOX_ERRORS.get(row.last_error or "", row.last_error)
            if row.last_error
            else None,
            approval_id=m.approval_id,
            outbox_item_id=m.outbox_item_id,
            sent_by=m.created_by,
            created_at=m.created_at,
        )
