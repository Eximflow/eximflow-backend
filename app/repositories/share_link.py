"""Share links (ADR 0391). Tenant-scoped by RLS like every repository; the only cross-tenant read
is `tenant_for_key` (the SECURITY DEFINER function `tenant_for_share_link`, migration 0492, which
returns a tenant id and nothing else).

Every read joins the link's shipment, so a member limited to some legal entities (ADR 0130) sees
only the links of shipments they can see."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import Select, and_, select, text
from sqlalchemy.sql.elements import ColumnElement

from app.core.share_tokens import ShareLinkStatus
from app.models.document import Document
from app.models.share_link import ShareLink
from app.models.shipment import Shipment
from app.models.user import User
from app.repositories.base import BaseRepository


def _status_is(status: ShareLinkStatus, now: datetime) -> ColumnElement[bool]:
    """The SQL twin of `share_tokens.status_of`."""
    live = ShareLink.revoked_at.is_(None)
    if status is ShareLinkStatus.REVOKED:
        return ShareLink.revoked_at.is_not(None)
    if status is ShareLinkStatus.PENDING_APPROVAL:
        return and_(live, ShareLink.approved.is_(False))
    if status is ShareLinkStatus.EXPIRED:
        return and_(live, ShareLink.approved.is_(True), ShareLink.expires_at <= now)
    return and_(live, ShareLink.approved.is_(True), ShareLink.expires_at > now)


class ShareLinkRepository(BaseRepository[ShareLink]):
    model = ShareLink

    def _visible(self) -> Select[ShareLink]:
        return select(ShareLink).join(Shipment, Shipment.id == ShareLink.shipment_id)

    async def get_visible(self, link_id: uuid.UUID, *, lock: bool = False) -> ShareLink | None:
        stmt = self._visible().where(ShareLink.id == link_id)
        if lock:
            stmt = stmt.with_for_update(of=ShareLink)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        now: datetime,
        shipment_id: uuid.UUID | None,
        status: ShareLinkStatus | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[ShareLink], str | None]:
        """Newest first, keyset-paged on `(created_at, id)`."""
        stmt = self._visible()
        if shipment_id is not None:
            stmt = stmt.where(ShareLink.shipment_id == shipment_id)
        if status is not None:
            stmt = stmt.where(_status_is(status, now))
        return await self.page(
            stmt,
            sort=[ShareLink.created_at, ShareLink.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def by_key_id(self, key_id: str) -> ShareLink | None:
        stmt = select(ShareLink).where(ShareLink.key_id == key_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def tenant_for_key(self, key_id: str) -> uuid.UUID | None:
        """Which workspace holds a link with this public id, whatever its state (no rows read)."""
        row = await self.db.execute(
            text("SELECT tenant_for_share_link(:key_id)"), {"key_id": key_id}
        )
        value = row.scalar_one_or_none()
        return uuid.UUID(str(value)) if value is not None else None

    # ---------------------------------------------------------------- what a link points at

    async def shipment(self, shipment_id: uuid.UUID) -> Shipment | None:
        """The shipment, archived or not, if the caller can see it."""
        stmt = select(Shipment).where(Shipment.id == shipment_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def documents_on_shipment(
        self, shipment_id: uuid.UUID, document_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Which of `document_ids` are live (not archived) documents of the shipment."""
        if not document_ids:
            return set()
        stmt = select(Document.id).where(
            Document.id.in_(set(document_ids)),
            Document.shipment_id == shipment_id,
            Document.archived_at.is_(None),
        )
        return set((await self.db.execute(stmt)).scalars())

    async def shipment_refs(self, shipment_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not shipment_ids:
            return {}
        stmt = select(Shipment.id, Shipment.ref).where(Shipment.id.in_(set(shipment_ids)))
        return {r[0]: str(r[1]) for r in (await self.db.execute(stmt)).all()}

    async def user_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(User.id, User.full_name).where(User.id.in_(set(ids)))
        return {r[0]: str(r[1]) for r in (await self.db.execute(stmt)).all()}


# --- #222 public share
from dataclasses import dataclass  # noqa: E402
from datetime import date  # noqa: E402

from sqlalchemy import update  # noqa: E402

from app.models.document import DocumentType  # noqa: E402
from app.models.orders import SalesOrder  # noqa: E402
from app.models.party import Party  # noqa: E402
from app.models.reference import ContainerType, Port  # noqa: E402
from app.models.shipment import Booking, Container, Milestone, ShipmentLine  # noqa: E402
from app.models.tenant import Tenant  # noqa: E402
from app.repositories.cost_documents import cost_bearing  # noqa: E402


@dataclass(frozen=True)
class PublicDocumentRow:
    """What the public page may know about one document of the link's shipment."""

    id: uuid.UUID
    lineage_id: uuid.UUID
    version: int
    shipment_id: uuid.UUID | None
    type_code: str
    category: str
    doc_number: str | None
    issued_on: date | None
    page_count: int | None
    size_bytes: int
    final: bool
    archived: bool
    cost_bearing: bool


@dataclass(frozen=True)
class PublicContainerRow:
    number: str
    size_type: str | None
    type_label: str | None
    seals: builtins.list[str]


class PublicShareRepository(ShareLinkRepository):
    """The public page's reads (#222), inside the link's own tenant transaction (RLS on). Each
    returns plain values or rows the service copies field by field."""

    async def record_view(self, link_id: uuid.UUID, *, now: datetime) -> None:
        """One UPDATE per successful view (no audit row)."""
        await self.db.execute(
            update(ShareLink)
            .where(ShareLink.id == link_id)
            .values(view_count=ShareLink.view_count + 1, last_viewed_at=now)
        )

    async def tenant(self, tenant_id: uuid.UUID) -> Tenant | None:
        return await self.db.get(Tenant, tenant_id)

    async def current_booking(self, shipment_id: uuid.UUID) -> Booking | None:
        stmt = select(Booking).where(
            Booking.shipment_id == shipment_id, Booking.is_current.is_(True)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def party_name(self, party_id: uuid.UUID | None) -> str | None:
        if party_id is None:
            return None
        stmt = select(Party.display_name, Party.legal_name).where(Party.id == party_id)
        row = (await self.db.execute(stmt)).one_or_none()
        return str(row[0] or row[1]) if row is not None else None

    async def customer_po_number(self, sales_order_id: uuid.UUID | None) -> str | None:
        if sales_order_id is None:
            return None
        stmt = select(SalesOrder.customer_po_number).where(SalesOrder.id == sales_order_id)
        value = (await self.db.execute(stmt)).scalar_one_or_none()
        return str(value) if value else None

    async def ports(self, codes: Sequence[str | None]) -> dict[str, tuple[str, str]]:
        """UN/LOCODE -> (name, country)."""
        wanted = {c for c in codes if c}
        if not wanted:
            return {}
        stmt = select(Port.unlocode, Port.name, Port.country_code).where(Port.unlocode.in_(wanted))
        return {str(r[0]): (str(r[1]), str(r[2])) for r in (await self.db.execute(stmt)).all()}

    async def goods(self, shipment_id: uuid.UUID) -> builtins.list[str]:
        stmt = (
            select(ShipmentLine.description)
            .where(ShipmentLine.shipment_id == shipment_id)
            .order_by(ShipmentLine.line_no)
        )
        return [str(d) for d in (await self.db.execute(stmt)).scalars()]

    async def containers(self, shipment_id: uuid.UUID) -> builtins.list[PublicContainerRow]:
        """The shipment's live containers that have a number."""
        stmt = (
            select(
                Container.container_number,
                Container.size_type,
                ContainerType.description,
                Container.seal_numbers,
            )
            .outerjoin(ContainerType, ContainerType.code == Container.size_type)
            .where(
                Container.shipment_id == shipment_id,
                Container.archived_at.is_(None),
                Container.container_number.is_not(None),
            )
            .order_by(Container.created_at, Container.id)
        )
        return [
            PublicContainerRow(
                number=str(r[0]),
                size_type=r[1],
                type_label=r[2],
                seals=[str(s) for s in (r[3] or [])],
            )
            for r in (await self.db.execute(stmt)).all()
        ]

    async def milestones(self, shipment_id: uuid.UUID) -> builtins.list[Milestone]:
        stmt = select(Milestone).where(Milestone.shipment_id == shipment_id)
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def public_documents(
        self, shipment_id: uuid.UUID, document_ids: Sequence[uuid.UUID] | None
    ) -> builtins.list[PublicDocumentRow]:
        """Candidates: the shipment's finalised live documents (`document_ids` None), or the
        named documents that are on the shipment. The link's rules are applied by the service."""
        stmt = (
            select(
                Document.id,
                Document.lineage_id,
                Document.version,
                Document.shipment_id,
                Document.document_type_code,
                DocumentType.category,
                Document.doc_number,
                Document.issued_on,
                Document.page_count,
                Document.size_bytes,
                Document.locked_at.is_not(None),
                Document.archived_at.is_not(None),
                cost_bearing(),
            )
            .join(DocumentType, DocumentType.code == Document.document_type_code)
            .where(Document.shipment_id == shipment_id)
        )
        if document_ids is None:
            stmt = stmt.where(Document.locked_at.is_not(None), Document.archived_at.is_(None))
        elif not document_ids:
            return []
        else:
            stmt = stmt.where(Document.id.in_(set(document_ids)))
        return [
            PublicDocumentRow(
                id=r[0],
                lineage_id=r[1],
                version=int(r[2]),
                shipment_id=r[3],
                type_code=str(r[4]),
                category=str(r[5]),
                doc_number=r[6],
                issued_on=r[7],
                page_count=r[8],
                size_bytes=int(r[9]),
                final=bool(r[10]),
                archived=bool(r[11]),
                cost_bearing=bool(r[12]),
            )
            for r in (await self.db.execute(stmt)).all()
        ]

    async def download_target(self, document_id: uuid.UUID) -> tuple[str, str] | None:
        """The document's object key and media type."""
        stmt = select(Document.storage_key, Document.mime_type).where(Document.id == document_id)
        row = (await self.db.execute(stmt)).one_or_none()
        return (str(row[0]), str(row[1])) if row is not None else None


# --- end #222
