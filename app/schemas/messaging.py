"""Messages from records (MSG-01, SHP-03l, PTY-03j), message templates (MSG-02) and the inbox by
hand (INB-01, INB-02, INB-04); ADRs 0096, 0097.

Recipients are a party and its contacts by id: a request carrying an address (`to`, `email`,
`phone`...) is refused by the schema itself (extra fields are an error)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.message_constants import (
    MAX_ATTACHMENTS,
    LogDirection,
    MessageChannel,
    MessagePurpose,
    OutboundStatus,
)
from app.core.subjects import SubjectType
from app.schemas.approval import ContactRef
from app.schemas.common import StrictModel
from app.schemas.pagination import Page

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Locale = Annotated[str, StringConstraints(pattern=r"^[a-z]{2}(-[A-Z]{2})?$")]
SubjectLine = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
Body = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
TemplateSubject = Annotated[str, StringConstraints(min_length=1, max_length=500)]
TemplateBody = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
WhatsAppName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,512}$")]
WhatsAppLanguage = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")]
MergeField = Annotated[str, StringConstraints(pattern=r"^[a-z_]+\.[a-z_]+$", max_length=80)]


# ---------------------------------------------------------------- templates


class MessageTemplateCreate(StrictModel):
    name: Name
    purpose: MessagePurpose = MessagePurpose.GENERAL
    channel: MessageChannel = MessageChannel.EMAIL
    locale: Locale = "en"
    subject_type: SubjectType | None = None
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    subject_template: TemplateSubject | None = None
    body_template: TemplateBody
    whatsapp_template_name: WhatsAppName | None = None
    whatsapp_language: WhatsAppLanguage | None = None
    whatsapp_parameters: Annotated[list[MergeField], Field(max_length=20)] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def _channel(self) -> MessageTemplateCreate:
        if self.channel is MessageChannel.WHATSAPP and self.subject_template is not None:
            raise ValueError("Only email templates have a subject.")
        if (self.whatsapp_template_name is None) != (self.whatsapp_language is None):
            raise ValueError("Give the WhatsApp template's name and language together.")
        if self.channel is MessageChannel.EMAIL and (
            self.whatsapp_template_name or self.whatsapp_parameters
        ):
            raise ValueError("WhatsApp template details belong to WhatsApp templates.")
        return self


class MessageTemplateUpdate(StrictModel):
    """Fields sent change; channel and purpose stay (make a new template instead)."""

    name: Name | None = None
    locale: Locale | None = None
    subject_type: SubjectType | None = None
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None
    subject_template: TemplateSubject | None = None
    body_template: TemplateBody | None = None
    whatsapp_template_name: WhatsAppName | None = None
    whatsapp_language: WhatsAppLanguage | None = None
    whatsapp_parameters: Annotated[list[MergeField], Field(max_length=20)] | None = None


class MessageTemplateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    purpose: MessagePurpose
    purpose_label: str = ""
    channel: MessageChannel
    locale: str
    subject_type: SubjectType | None
    description: str | None
    subject_template: str | None
    body_template: str
    whatsapp_template_name: str | None
    whatsapp_language: str | None
    whatsapp_parameters: list[str]
    version: int
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class MessageTemplatePage(Page[MessageTemplateRead]):
    pass


class MergeFieldGroup(BaseModel):
    group: str
    fields: list[str]


class TemplateRenderRequest(StrictModel):
    subject_type: SubjectType
    subject_id: uuid.UUID
    # Whose name `{{ contact.name }}` prints (a contact of the record's party).
    contact_id: uuid.UUID | None = None


class WhatsAppTemplateRead(BaseModel):
    name: str
    language: str
    parameters: list[str]


class TemplateRenderRead(BaseModel):
    template_id: uuid.UUID
    channel: MessageChannel
    subject: str | None
    body: str
    # Merge fields with no value in master data: shown as `[missing: …]`, never invented.
    missing: list[str]
    whatsapp_template: WhatsAppTemplateRead | None = None


# ---------------------------------------------------------------- sending


class MessageCreate(StrictModel):
    """Send email or WhatsApp from any record (MSG-01). The person sending is the approval."""

    acknowledged_message_id: uuid.UUID | None = None

    subject_type: SubjectType
    subject_id: uuid.UUID
    channel: MessageChannel
    party_id: uuid.UUID
    contact_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=10)]
    template_id: uuid.UUID | None = None
    subject: SubjectLine | None = None
    body: Body | None = None
    document_ids: Annotated[list[uuid.UUID], Field(max_length=MAX_ATTACHMENTS)] = Field(
        default_factory=list
    )
    send_at: AwareDatetime | None = None
    # A first message to a contact needs this (hard rule 2: never automatic, always confirmed).
    confirm_first_contact: bool = False

    @model_validator(mode="after")
    def _shape(self) -> MessageCreate:
        if len(set(self.contact_ids)) != len(self.contact_ids):
            raise ValueError("Each contact once.")
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("Each document once.")
        if self.template_id is None and self.body is None:
            raise ValueError("Write the message or choose a template.")
        return self


class AttachmentRef(BaseModel):
    document_id: uuid.UUID
    document_type_code: str | None = None
    filename: str | None = None
    # --- #681 reissue: out of date when the person sent (not now).
    out_of_date: bool = False
    # --- end #681 reissue


class OutboundMessageRead(BaseModel):
    id: uuid.UUID
    subject_type: SubjectType
    subject_id: uuid.UUID
    channel: MessageChannel
    party_id: uuid.UUID
    party_name: str | None
    contacts: list[ContactRef]
    subject: str | None
    body: str
    attachments: list[AttachmentRef]
    template_id: uuid.UUID | None
    whatsapp_template_name: str | None
    thread_id: uuid.UUID | None
    status: OutboundStatus
    status_label: str
    send_at: datetime | None
    # Until when `POST /outbox/{outbox_item_id}/undo` takes it back.
    undo_until: datetime | None
    sent_at: datetime | None
    error: str | None
    approval_id: uuid.UUID
    outbox_item_id: uuid.UUID
    sent_by: uuid.UUID | None
    created_at: datetime


# ---------------------------------------------------------------- communication log


class LogAttachment(BaseModel):
    """A file sent with a logged message."""

    document_id: uuid.UUID
    # Whether the generated document was out of date when it was sent (stored at send time, not
    # recomputed). Null for a file that is not a generated document and for inbound mail.
    out_of_date_when_sent: bool | None = None


class CommunicationEntry(BaseModel):
    """One message sent from or received about a record, newest first."""

    direction: LogDirection
    id: uuid.UUID
    at: datetime
    channel: MessageChannel
    party_id: uuid.UUID | None
    subject: str | None
    preview: str
    status: OutboundStatus | None
    status_label: str
    thread_id: uuid.UUID | None
    attachment_count: int
    # Outbound: the files sent (ids from the send, in order); inbound: empty.
    attachments: list[LogAttachment] = Field(default_factory=list)
    # Outbound: who sent it and to which contacts; inbound: who wrote.
    sent_by: uuid.UUID | None = None
    contacts: list[ContactRef] = Field(default_factory=list)
    from_address: str | None = None
    from_name: str | None = None
    outbox_item_id: uuid.UUID | None = None


class CommunicationLog(Page[CommunicationEntry]):
    pass


# ---------------------------------------------------------------- inbox by hand


class ThreadUpdate(StrictModel):
    """Assign (or `null` to unassign), archive and mark read; only the fields sent change."""

    assigned_to: uuid.UUID | None = None
    archived: bool | None = None
    read: bool | None = None

    @model_validator(mode="after")
    def _something(self) -> ThreadUpdate:
        if not self.model_fields_set:
            raise ValueError("Send at least one field to change.")
        if "archived" in self.model_fields_set and self.archived is None:
            raise ValueError("archived is true or false.")
        if "read" in self.model_fields_set and self.read is None:
            raise ValueError("read is true or false.")
        return self


class ReplyCreate(StrictModel):
    """Reply by hand (INB-04), the manual twin of `POST …/draft-reply`."""

    body: Body | None = None
    template_id: uuid.UUID | None = None
    subject: SubjectLine | None = None
    # Default: the sender's contact record, else the party's primary contact on this channel.
    contact_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = Field(default_factory=list)
    document_ids: Annotated[list[uuid.UUID], Field(max_length=MAX_ATTACHMENTS)] = Field(
        default_factory=list
    )
    send_at: AwareDatetime | None = None
    confirm_first_contact: bool = False

    @model_validator(mode="after")
    def _text(self) -> ReplyCreate:
        if self.template_id is None and self.body is None:
            raise ValueError("Write the reply or choose a template.")
        return self


class AttachmentSave(StrictModel):
    """Save an email attachment as a document on a record (INB-02)."""

    subject_type: SubjectType
    subject_id: uuid.UUID
    document_type_code: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=32),
        ]
        | None
    ) = None
