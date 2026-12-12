"""The public share page (POR-01, #222, ADR 0391 "Public view"): someone outside the workspace
opens `/s/{token}` with no account and sees the shipment's status and the documents the link
allows, and downloads them if the link allows it.

No user and no permissions: the token is the only credential and the link's own limits are the
only rules. Resolution, in this order:

1. `share_tokens.parse(token)`: malformed -> 404 `share_not_found` (no lookup is made).
2. `tenant_for_share_link(key_id)` (SECURITY DEFINER, migration 0492) in a session with no tenant:
   the workspace of the link with that public id, whatever its state; NULL -> 404.
3. That workspace's own RLS transaction as `ActorType.SYSTEM` (the Tally bridge pattern): the link
   by key id, then `share_tokens.matches` in constant time; mismatch -> 404.
4. Only then the state: revoked -> 410 `share_revoked`, expired -> 410 `share_expired`, pending
   approval -> 404. A caller without the secret learns nothing beyond "not found".

What is shown (`visible_documents`, pure): only finalised, live documents of the link's shipment;
for a `shipment` link the latest finalised version of each lineage at view time (never internal
documents), for a `document_set` exactly the chosen ones that are still final. Commercial
documents (categories commercial, insurance, financial, but never the packing list, and any
document that shows supplier costs) and the invoice value only with `show_commercial`. Bank
statements never.

Each successful view increments `view_count` and sets `last_viewed_at` (one UPDATE, no audit row).
Each download is a signed URL valid for at most 5 minutes, named from the document's type and
number (`PL-PL-26-0418.pdf`), never the uploader's file name; it writes one
`share_link.downloaded` audit row on the shipment (document id, link id; no IP). Nothing here logs the token: logs carry the link id and the token's hint only.
"""

from __future__ import annotations

import builtins
import mimetypes
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from app.clients.storage.base import ObjectStorage
from app.core import clock, share_tokens
from app.core.constants import ActorType, ErrorClass, TenantStatus
from app.core.copy import DOCUMENT_TYPES
from app.core.copy.public_shares import PUBLIC_SHARES
from app.core.document_constants import DocumentCategory
from app.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from app.core.logging import get_logger
from app.core.share_tokens import ShareLinkStatus, ShareSubjectType
from app.core.shipment_constants import MilestoneCode, TransportMode
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.models.share_link import ShareLink
from app.models.shipment import Shipment
from app.repositories.activity import AuditRepository
from app.repositories.share_link import PublicDocumentRow, PublicShareRepository
from app.schemas.approval import MoneyRead
from app.schemas.document import SignedUrlRead
from app.schemas.public_shares import (
    PublicShareContainer,
    PublicShareDocument,
    PublicShareLink,
    PublicShareMilestone,
    PublicSharePlace,
    PublicShareRead,
    PublicShareShipment,
    PublicShareWorkspace,
)
from app.services.document_service import BANK_STATEMENT_TYPE

log = get_logger("public_shares")

DOWNLOADED: Final = "share_link.downloaded"
SHIPMENT_SUBJECT: Final = "shipment"
# Signed URLs (document downloads, the logo) live at most this long.
MAX_URL_TTL: Final = timedelta(minutes=5)
# Longer tokens are never parsed (a bound on the work an anonymous request can cause).
MAX_TOKEN_LENGTH: Final = 128
MAX_GOODS_LENGTH: Final = 500

# Shown only when the link shows commercial values.
COMMERCIAL_CATEGORIES: Final = frozenset(
    {DocumentCategory.COMMERCIAL, DocumentCategory.INSURANCE, DocumentCategory.FINANCIAL}
)
# Never on a whole-shipment link (a member can still choose one for a document set).
INTERNAL_CATEGORIES: Final = frozenset({DocumentCategory.INTERNAL})
# Milestones in the order a shipment goes through them.
_MILESTONE_ORDER: Final = {code.value: i for i, code in enumerate(MilestoneCode)}

# Document types that the catalogue files under a commercial category but that carry no
# values: shown on every link (the packing list, by the orchestrator's decision on #222).
NOT_COMMERCIAL_TYPES: Final = frozenset({"PL"})
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_EXTENSION = re.compile(r"^\.[A-Za-z0-9]{1,5}$")
MAX_NAME_LENGTH: Final = 120


class ShareGoneError(AppError):
    """410: the secret matched, but the link is expired or revoked."""

    http_status = 410
    error_class = ErrorClass.NOT_FOUND


def share_not_found() -> NotFoundError:
    return NotFoundError(PUBLIC_SHARES["not_found"], details={"code": "share_not_found"})


def _gone(code: str, key: str) -> ShareGoneError:
    return ShareGoneError(PUBLIC_SHARES[key], details={"code": code})


def check_state(link: ShareLink, *, now: datetime) -> None:
    """The link's state, looked at only after the secret matched."""
    state = share_tokens.status_of(
        revoked_at=link.revoked_at,
        approved=link.approved,
        expires_at=link.expires_at,
        now=now,
    )
    if state is ShareLinkStatus.REVOKED:
        raise _gone("share_revoked", "revoked")
    if state is ShareLinkStatus.EXPIRED:
        raise _gone("share_expired", "expired")
    if state is ShareLinkStatus.PENDING_APPROVAL:
        raise share_not_found()


def is_commercial(row: PublicDocumentRow) -> bool:
    if row.cost_bearing:
        return True
    return row.category in COMMERCIAL_CATEGORIES and row.type_code not in NOT_COMMERCIAL_TYPES


def download_name(
    *, type_code: str, number: str | None, document_id: uuid.UUID, mime_type: str
) -> str:
    """The file name a download gets: `<type>-<number><ext>` (`<type>-<id8>` without a number),
    only `[A-Za-z0-9._-]`, never the uploader's file name."""
    stem = (
        f"{type_code}-{number}"
        if number and number.strip()
        else f"{type_code}-{document_id.hex[:8]}"
    )
    stem = _UNSAFE_NAME.sub("-", stem).strip("-.") or "document"
    ext = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip().lower()) or ""
    if not _EXTENSION.match(ext):
        ext = ""
    return stem[: MAX_NAME_LENGTH - len(ext)] + ext


def visible_documents(
    *,
    subject_type: ShareSubjectType,
    shipment_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    show_commercial: bool,
    candidates: Sequence[PublicDocumentRow],
) -> builtins.list[PublicDocumentRow]:
    """The documents a link shows, from candidate rows (pure). Only finalised, live documents of
    the link's shipment, never a bank statement; commercial ones only with `show_commercial`. A
    whole-shipment link shows the latest finalised version of each lineage (no internal
    documents), ordered by type then number; a document set exactly its chosen documents, in
    the chosen order."""

    def allowed(row: PublicDocumentRow) -> bool:
        return (
            row.final
            and not row.archived
            and row.shipment_id == shipment_id
            and row.type_code != BANK_STATEMENT_TYPE
            and (show_commercial or not is_commercial(row))
        )

    if subject_type is ShareSubjectType.DOCUMENT_SET:
        by_id = {row.id: row for row in candidates}
        chosen = [by_id[d] for d in dict.fromkeys(document_ids) if d in by_id]
        return [row for row in chosen if allowed(row)]

    latest: dict[uuid.UUID, PublicDocumentRow] = {}
    for row in candidates:
        if not row.final or row.archived:
            continue
        held = latest.get(row.lineage_id)
        if held is None or row.version > held.version:
            latest[row.lineage_id] = row
    shown = [
        row for row in latest.values() if allowed(row) and row.category not in INTERNAL_CATEGORIES
    ]
    return sorted(shown, key=lambda r: (r.type_code, r.doc_number or "", str(r.id)))


def goods_summary(descriptions: Sequence[str]) -> str:
    """The shipment's goods in one line: each distinct line description once."""
    distinct = [d.strip() for d in dict.fromkeys(descriptions) if d and d.strip()]
    text = "; ".join(" ".join(d.split()) for d in distinct)
    return text if len(text) <= MAX_GOODS_LENGTH else text[: MAX_GOODS_LENGTH - 1] + "…"


def redacted_token(token: str) -> str:
    """What logs may carry for a token: its public key id, never the secret."""
    parsed = share_tokens.parse(token) if len(token) <= MAX_TOKEN_LENGTH else None
    return f"{share_tokens.SHARE_TOKEN_PREFIX}{parsed.key_id}.***" if parsed else "***"


@dataclass(frozen=True)
class _Opened:
    ctx: TenantContext
    repo: PublicShareRepository
    link: ShareLink


class PublicShareService:
    def __init__(
        self,
        sessions: SessionMaker,
        storage: ObjectStorage,
        *,
        url_ttl: timedelta = MAX_URL_TTL,
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._url_ttl = min(url_ttl, MAX_URL_TTL)

    # ---------------------------------------------------------------- resolution

    @asynccontextmanager
    async def _open(self, token: str) -> AsyncIterator[_Opened]:
        parsed = share_tokens.parse(token) if len(token) <= MAX_TOKEN_LENGTH else None
        if parsed is None:
            raise share_not_found()
        async with system_session(self._sessions) as db:
            tenant_id = await PublicShareRepository(db).tenant_for_key(parsed.key_id)
        if tenant_id is None:
            raise share_not_found()
        ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
        async with tenant_session(ctx, self._sessions) as db:
            repo = PublicShareRepository(db)
            link = await repo.by_key_id(parsed.key_id)
            if link is None or not share_tokens.matches(parsed.token, link.secret_hash):
                log.info("public_share_secret_mismatch", key_id=parsed.key_id)
                raise share_not_found()
            check_state(link, now=clock.now())
            tenant = await repo.tenant(tenant_id)
            # A suspended or deleted workspace shares nothing: the same 404.
            if tenant is None or tenant.status != TenantStatus.ACTIVE.value:
                raise share_not_found()
            yield _Opened(ctx, repo, link)

    # ---------------------------------------------------------------- reads

    async def view(self, token: str) -> PublicShareRead:
        async with self._open(token) as opened:
            read = await self._read(opened)
            await opened.repo.record_view(opened.link.id, now=clock.now())
        log.info(
            "public_share_viewed",
            share_link_id=str(opened.link.id),
            token_hint=opened.link.token_hint,
        )
        return read

    async def download(self, token: str, raw_document_id: str) -> SignedUrlRead:
        async with self._open(token) as opened:
            link = opened.link
            if not link.allow_download:
                raise PermissionDeniedError(
                    PUBLIC_SHARES["download_not_allowed"],
                    details={"code": "download_not_allowed"},
                )
            document_id = _parse_uuid(raw_document_id)
            shown = {d.id: d for d in await self._visible(opened.repo, link)}
            row = shown.get(document_id) if document_id is not None else None
            target = await opened.repo.download_target(row.id) if row is not None else None
            if row is None or target is None:
                raise NotFoundError(
                    PUBLIC_SHARES["document_not_shared"], details={"code": "document_not_shared"}
                )
            storage_key, mime_type = target
            # Signed here rather than by `DocumentService.download_url`, which names the file
            # after the uploader's original file name (#222 review): the link's rules above
            # already decided what may be downloaded.
            url = await self._storage.signed_url(
                opened.ctx,
                storage_key,
                self._url_ttl,
                download_name=download_name(
                    type_code=row.type_code,
                    number=row.doc_number,
                    document_id=row.id,
                    mime_type=mime_type,
                ),
            )
            signed = SignedUrlRead(url=url, expires_at=clock.now() + self._url_ttl)
            await AuditRepository(opened.repo.db).record(
                opened.ctx,
                action=DOWNLOADED,
                subject_type=SHIPMENT_SUBJECT,
                subject_id=link.shipment_id,
                summary=PUBLIC_SHARES["audit_downloaded"].format(
                    recipient_name=link.recipient_name, hint=link.token_hint
                )[:500],
                changes={"document_id": str(document_id), "share_link_id": str(link.id)},
            )
        log.info(
            "public_share_downloaded",
            share_link_id=str(link.id),
            token_hint=link.token_hint,
            document_id=str(document_id),
        )
        return signed

    # ---------------------------------------------------------------- building the page

    async def _visible(
        self, repo: PublicShareRepository, link: ShareLink
    ) -> builtins.list[PublicDocumentRow]:
        subject = ShareSubjectType(link.subject_type)
        ids = list(link.document_ids)
        candidates = await repo.public_documents(
            link.shipment_id, ids if subject is ShareSubjectType.DOCUMENT_SET else None
        )
        return visible_documents(
            subject_type=subject,
            shipment_id=link.shipment_id,
            document_ids=ids,
            show_commercial=link.show_commercial,
            candidates=candidates,
        )

    async def _read(self, opened: _Opened) -> PublicShareRead:
        repo, link = opened.repo, opened.link
        shipment = await repo.shipment(link.shipment_id)
        tenant = await repo.tenant(opened.ctx.tenant_id)
        if shipment is None or tenant is None:
            raise share_not_found()
        logo_url = (
            await self._storage.signed_url(opened.ctx, tenant.logo_key, MAX_URL_TTL)
            if tenant.logo_key is not None
            else None
        )
        documents = await self._visible(repo, link)
        return PublicShareRead(
            workspace=PublicShareWorkspace(
                name=tenant.name, country=tenant.country, logo_url=logo_url
            ),
            link=PublicShareLink(
                subject_type=ShareSubjectType(link.subject_type),
                recipient_name=link.recipient_name,
                expires_at=link.expires_at,
                allow_download=link.allow_download,
                note=link.note,
            ),
            shipment=await self._shipment(repo, shipment, show_commercial=link.show_commercial),
            documents=[
                PublicShareDocument(
                    id=d.id,
                    type_label=DOCUMENT_TYPES.get(d.type_code, d.type_code),
                    number=d.doc_number,
                    category=DocumentCategory(d.category),
                    issued_on=d.issued_on,
                    pages=d.page_count or 0,
                    size_bytes=d.size_bytes,
                )
                for d in documents
            ],
        )

    async def _shipment(
        self, repo: PublicShareRepository, shipment: Shipment, *, show_commercial: bool
    ) -> PublicShareShipment:
        booking = await repo.current_booking(shipment.id)
        ports = await repo.ports([shipment.pol, shipment.pod])
        milestones = sorted(
            await repo.milestones(shipment.id), key=lambda m: _MILESTONE_ORDER.get(m.code, 99)
        )
        actual = {m.code: m.actual_at for m in milestones}
        invoice_value = (
            MoneyRead(amount=shipment.value_amount, currency=shipment.value_currency)
            if show_commercial
            and shipment.value_amount is not None
            and shipment.value_currency is not None
            else None
        )
        return PublicShareShipment(
            ref=shipment.ref,
            buyer_po_ref=await repo.customer_po_number(shipment.sales_order_id),
            mode=TransportMode(shipment.mode),
            origin=_place(shipment.pol, ports, shipment.place_of_receipt, shipment.origin_country),
            destination=_place(
                shipment.pod, ports, shipment.place_of_delivery, shipment.destination_country
            ),
            etd=shipment.etd,
            eta=shipment.eta,
            atd=actual.get(MilestoneCode.SAILED.value),
            ata=actual.get(MilestoneCode.ARRIVED.value),
            carrier=await repo.party_name(booking.carrier_id) if booking else None,
            vessel=booking.vessel_name if booking else None,
            voyage=booking.voyage_no if booking else None,
            goods=goods_summary(await repo.goods(shipment.id)),
            containers=[
                PublicShareContainer(
                    no=c.number,
                    type=c.type_label or c.size_type or "",
                    seal=", ".join(c.seals) or None,
                )
                for c in await repo.containers(shipment.id)
            ],
            invoice_value=invoice_value,
            milestones=[
                PublicShareMilestone(
                    code=MilestoneCode(m.code),
                    planned_at=m.planned_at,
                    actual_at=m.actual_at,
                    location=m.location,
                )
                for m in milestones
            ],
        )


def _place(
    code: str | None,
    ports: dict[str, tuple[str, str]],
    fallback_name: str | None,
    fallback_country: str | None,
) -> PublicSharePlace:
    found = ports.get(code or "")
    if found is not None:
        return PublicSharePlace(code=code or "", name=found[0], country=found[1])
    return PublicSharePlace(
        code=code or "", name=fallback_name or code or "", country=fallback_country or ""
    )


def _parse_uuid(raw: str) -> uuid.UUID | None:
    if len(raw) > 64:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None
