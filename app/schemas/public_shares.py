"""The public share page (POR-01, #222): what a share link shows someone with no account.

The wire shape is the frontend's `PublicShare` (`lib/api/share-links/types.ts`), field for field.
Every model here is built from explicit fields by `PublicShareService` (never `from_attributes`
on an internal model), so nothing the link doesn't allow can reach the payload by accident: no
party contact, bank field, internal note, user email, tenant id or token.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel

from app.core.document_constants import DocumentCategory
from app.core.share_tokens import ShareSubjectType
from app.core.shipment_constants import MilestoneCode, TransportMode
from app.schemas.approval import MoneyRead


class PublicShareWorkspace(BaseModel):
    """The sharing company: display name, country and logo only."""

    name: str
    country: str
    logo_url: str | None


class PublicShareLink(BaseModel):
    subject_type: ShareSubjectType
    recipient_name: str
    expires_at: datetime
    allow_download: bool
    note: str | None


class PublicSharePlace(BaseModel):
    """A UN/LOCODE (empty when not set yet), its name and country."""

    code: str
    name: str
    country: str


class PublicShareContainer(BaseModel):
    no: str
    type: str
    seal: str | None


class PublicShareMilestone(BaseModel):
    code: MilestoneCode
    planned_at: datetime | None
    actual_at: datetime | None
    location: str | None


class PublicShareShipment(BaseModel):
    ref: str
    buyer_po_ref: str | None
    mode: TransportMode
    origin: PublicSharePlace
    destination: PublicSharePlace
    etd: datetime | None
    eta: datetime | None
    atd: datetime | None
    ata: datetime | None
    carrier: str | None
    vessel: str | None
    voyage: str | None
    goods: str
    containers: list[PublicShareContainer]
    # Only when the link shows commercial values.
    invoice_value: MoneyRead | None
    milestones: list[PublicShareMilestone]


class PublicShareDocument(BaseModel):
    id: uuid.UUID
    type_label: str
    number: str | None
    category: DocumentCategory
    issued_on: date | None
    pages: int
    size_bytes: int


class PublicShareRead(BaseModel):
    workspace: PublicShareWorkspace
    link: PublicShareLink
    shipment: PublicShareShipment
    documents: list[PublicShareDocument]
