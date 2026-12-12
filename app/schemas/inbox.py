"""Inbox screen: email and WhatsApp threads, their messages, risk flags and candidate links."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_validator

from app.core.integration_constants import (
    IntegrationProvider,
    LinkStatus,
    MessageDirection,
    ReferenceKind,
    RiskFlag,
    ThreadChannel,
)
from app.schemas.common import StrictModel


class InboxFilter(StrEnum):
    ALL = "all"
    NEEDS_LINKING = "needs_linking"
    RISK = "risk"
    # The inbox by hand (ADR 0097): assigned to me, not read yet, archived.
    MINE = "mine"
    UNREAD = "unread"
    ARCHIVED = "archived"


class RiskDetail(BaseModel):
    flag: RiskFlag
    label: str
    detail: str
    evidence: str | None = None
    message_id: uuid.UUID | None = None


class CandidateReference(BaseModel):
    kind: ReferenceKind
    value: str
    source: str
    message_id: uuid.UUID | None = None


class ThreadSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    channel: ThreadChannel
    provider: IntegrationProvider
    subject: str | None
    participants: list[str]
    party_id: uuid.UUID | None
    shipment_id: uuid.UUID | None
    order_id: uuid.UUID | None
    link_status: LinkStatus
    summary: str | None
    risk_flags: list[RiskFlag]
    held: bool
    hold_reason: RiskFlag | None
    message_count: int
    last_message_at: datetime | None
    last_message_preview: str | None
    updated_at: datetime
    # The inbox by hand (ADR 0097); `version` is the ETag of `PATCH /inbox/threads/{id}`.
    assigned_to: uuid.UUID | None = None
    assigned_at: datetime | None = None
    read_at: datetime | None = None
    unread: bool = False
    archived: bool = False
    archived_at: datetime | None = None
    version: int = 1


class AttachmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    message_id: uuid.UUID
    filename: str
    mime_type: str | None
    size_bytes: int | None
    sha256: str | None
    stored: bool
    document_id: uuid.UUID | None
    risk_reason: str | None


class MessageRead(BaseModel):
    id: uuid.UUID
    direction: MessageDirection
    from_address: str | None
    from_name: str | None
    to: list[str]
    cc: list[str]
    subject: str | None
    sent_at: datetime | None
    preview: str
    language: str | None
    is_forwarded: bool
    forwarded_by: str | None
    original_from: str | None
    risk_flags: list[RiskFlag]
    attachments: list[AttachmentRead]
    # The member who sent or forwarded it to the EximFlow WhatsApp number (#659); else null.
    sent_by_user_id: uuid.UUID | None


class ThreadDetail(ThreadSummary):
    risk_details: list[RiskDetail]
    candidate_refs: list[CandidateReference]
    messages: list[MessageRead]


class MessageBody(BaseModel):
    """The plain-text body. HTML is never returned: it is untrusted and may carry trackers."""

    message_id: uuid.UUID
    text: str


class ThreadLink(StrictModel):
    """Link a thread to exactly one shipment or order, or mark it as not needing a link."""

    shipment_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    ignore: bool = False

    @model_validator(mode="after")
    def _exactly_one(self) -> ThreadLink:
        chosen = sum([self.shipment_id is not None, self.order_id is not None, self.ignore])
        if chosen != 1:
            raise ValueError("Choose one: a shipment, an order, or ignore.")
        return self
