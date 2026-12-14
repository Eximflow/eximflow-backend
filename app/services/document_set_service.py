"""Document sets (ADR 0357, DOC-10): pick documents of one shipment, order them, set originals and
copies, merge them into one stored PDF and send it as one message.

- Items are documents of the set's shipment (422 `set_document_foreign`), each once (422
  `set_item_duplicate`), at positions 1..n in the order given; `items` on a PATCH replaces the
  whole list.
- `merge` renders a one-page cover (a small sandboxed template through the HTML->PDF port, the
  same path compose uses), then joins the cover and every item's file in order through the
  rendering port's `merge_pdfs` (copies are a print instruction on the cover, never duplicated
  pages). The result is stored with `DocumentService.store_generated` as a `DOCUMENT_SET`
  document in the set's own lineage, so a re-merge is its next version.
- Any change to what the merged file shows (name, purpose, LC, items) puts a merged or sent set
  back to `draft`; `merged_document_id` keeps pointing at the last merged file (history).
- `send` is a message from the shipment through `MessageService` (ADR 0096): the recipient party
  and contacts are checked against master data there (hard rule 3), the person's send is the
  approval (hard rule 2) and the outbox carries it (hard rule 4).
- Answers in this order (ADR 0074): 404, archived (409 `set_archived`), then the version (412).
"""

from __future__ import annotations

import builtins
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.clients.pdf.base import PdfRenderer, PdfRenderError
from app.clients.rendering.base import DocumentRenderer, RenderError
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    UnprocessableError,
    UpstreamUnavailableError,
)
from app.core.http import ensure_version
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.message_constants import MessageChannel
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.document import Document
from app.models.document_set import DocumentSet, DocumentSetItem
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.document_set import DocumentSetRepository, ItemRow
from app.schemas.document import GeneratedFile
from app.schemas.document_set import (
    DocumentSetChannel,
    DocumentSetCreate,
    DocumentSetItemIn,
    DocumentSetItemRead,
    DocumentSetPurpose,
    DocumentSetRead,
    DocumentSetSend,
    DocumentSetStatus,
    DocumentSetUpdate,
)
from app.schemas.messaging import MessageCreate, OutboundMessageRead
from app.schemas.pagination import Page
from app.services.compose.rendering import render as render_template
from app.services.document_service import DocumentService
from app.services.message_service import MessageService

log = get_logger("document_sets")

SUBJECT = "document_set"
DOCUMENT_SET_TYPE = "DOCUMENT_SET"
PDF = "application/pdf"
T = copy.DOCUMENT_SETS
# What the merged file shows: changing any of these makes a merged set stale.
_COVER_FIELDS = ("name", "purpose", "lc_id", "items")
_SENDABLE = (DocumentSetStatus.MERGED.value, DocumentSetStatus.SENT.value)

# One A4 page for up to 40 items (the item limit): small type, tight rows.
COVER_TEMPLATE = """<!DOCTYPE html>
<html lang="{{ lang }}">
<head>
<meta charset="utf-8">
<title>{{ name }}</title>
<style>
@page { size: A4; margin: 14mm; }
body { font-family: sans-serif; font-size: 8.5pt; color: #111; }
h1 { font-size: 15pt; margin: 0 0 2mm 0; }
h2 { font-size: 10pt; margin: 0 0 4mm 0; font-weight: normal; }
dl { margin: 0 0 4mm 0; }
dt { float: left; width: 32mm; color: #555; }
dd { margin: 0 0 1mm 34mm; }
table { width: 100%; border-collapse: collapse; }
th, td { border-bottom: 0.3pt solid #999; padding: 0.8mm 1.2mm; text-align: left; }
td.n, th.n { text-align: right; }
p.footer { margin-top: 4mm; color: #555; }
</style>
</head>
<body>
<h1>{{ labels.cover_title }}</h1>
<h2>{{ name }}</h2>
<dl>
<dt>{{ labels.cover_shipment }}</dt><dd>{{ shipment_ref }}</dd>
<dt>{{ labels.cover_purpose }}</dt><dd>{{ purpose }}</dd>
{% if lc_number %}
<dt>{{ labels.cover_lc }}</dt><dd>{{ lc_number }}</dd>
{% endif %}
{% if recipient %}
<dt>{{ labels.cover_recipient }}</dt><dd>{{ recipient }}</dd>
{% endif %}
</dl>
<table>
<thead><tr>
<th class="n">{{ labels.cover_no }}</th><th>{{ labels.cover_document }}</th>
<th>{{ labels.cover_number }}</th><th class="n">{{ labels.cover_originals }}</th>
<th class="n">{{ labels.cover_copies }}</th><th class="n">{{ labels.cover_pages }}</th>
</tr></thead>
<tbody>
{% for row in rows %}
<tr><td class="n">{{ row.position }}</td><td>{{ row.document }}</td><td>{{ row.number }}</td>
<td class="n">{{ row.originals }}</td><td class="n">{{ row.copies }}</td>
<td class="n">{{ row.pages }}</td></tr>
{% endfor %}
</tbody>
</table>
<p class="footer">{{ labels.cover_footer }}</p>
</body>
</html>
"""


@dataclass(frozen=True)
class DocumentSetRepositories:
    sets: DocumentSetRepository
    audit: AuditRepository
    events: EventRepository


@dataclass(frozen=True)
class CoverRow:
    position: int
    document: str
    number: str
    originals: int
    copies: int
    pages: str


def _unprocessable(code: str, message: str, **details: Any) -> UnprocessableError:
    return UnprocessableError(message, details={"code": code, **details})


def _conflict(code: str, message: str, **details: Any) -> ConflictError:
    return ConflictError(message, details={"code": code, **details})


def check_items(items: Sequence[DocumentSetItemIn]) -> None:
    """Each document once (422 `set_item_duplicate`)."""
    seen: set[uuid.UUID] = set()
    duplicates: builtins.list[str] = []
    for item in items:
        if item.document_id in seen:
            duplicates.append(str(item.document_id))
        seen.add(item.document_id)
    if duplicates:
        raise _unprocessable("set_item_duplicate", T["item_duplicate"], document_ids=duplicates)


def foreign_documents(
    items: Sequence[DocumentSetItemIn], documents: dict[uuid.UUID, Document], shipment_id: uuid.UUID
) -> builtins.list[uuid.UUID]:
    """Items that aren't live, current documents of the shipment (unknown, archived, a superseded
    version, another shipment's, or another set's merged file), in the order given."""
    out: builtins.list[uuid.UUID] = []
    for item in items:
        doc = documents.get(item.document_id)
        if (
            doc is None
            or doc.archived_at is not None
            or not doc.is_current
            or doc.shipment_id != shipment_id
            or doc.document_type_code == DOCUMENT_SET_TYPE
        ):
            out.append(item.document_id)
    return out


def item_rows(
    tenant_id: uuid.UUID, set_id: uuid.UUID, items: Sequence[DocumentSetItemIn]
) -> builtins.list[DocumentSetItem]:
    """Positions 1..n in the order given."""
    return [
        DocumentSetItem(
            tenant_id=tenant_id,
            set_id=set_id,
            document_id=item.document_id,
            position=position,
            originals=item.originals,
            copies=item.copies,
        )
        for position, item in enumerate(items, start=1)
    ]


def item_key(items: Sequence[tuple[uuid.UUID, int, int]]) -> builtins.list[str]:
    """Items as comparable, audit-friendly strings: `<document>:<originals>+<copies>`."""
    return [f"{doc}:{originals}+{copies}" for doc, originals, copies in items]


def is_final(document: Document) -> bool:
    return document.locked_at is not None


def document_label(document: Document) -> str:
    return copy.DOCUMENT_TYPES.get(document.document_type_code, document.document_type_code)


def cover_html(
    *,
    name: str,
    shipment_ref: str,
    purpose: DocumentSetPurpose,
    lc_number: str | None,
    recipient: str | None,
    rows: Sequence[CoverRow],
) -> str:
    """The cover page: what the set holds, in order, with originals and copies to print. Rendered
    in the compose sandbox (autoescaped: a document number like `<A&B>` prints as text)."""
    return render_template(
        COVER_TEMPLATE,
        {
            "labels": T,
            "name": name,
            "shipment_ref": shipment_ref,
            "purpose": copy.DOCUMENT_SET_PURPOSES[purpose.value],
            "lc_number": lc_number,
            "recipient": recipient,
            "rows": list(rows),
        },
    )


def merged_filename(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()[:80]
    return f"{slug or 'document-set'}.pdf"


class DocumentSetService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: DocumentSetRepositories,
        *,
        documents: DocumentService,
        storage: ObjectStorage,
        renderer: DocumentRenderer,
        pdf: PdfRenderer,
        messages: MessageService,
        costs_visible: bool = True,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._documents = documents
        self._storage = storage
        self._renderer = renderer
        self._pdf = pdf
        self._messages = messages
        # Readers who may not see supplier costs (ADR 0025) don't see cost-bearing items.
        self._costs_visible = costs_visible

    # ================================================================ writes

    async def create(self, data: DocumentSetCreate) -> DocumentSetRead:
        shipment = await self._r.sets.live_shipment(data.shipment_id)
        if shipment is None:
            raise _unprocessable("shipment_not_found", T["shipment_not_found"], field="shipment_id")
        await self._check_refs(lc_id=data.lc_id, recipient_party_id=data.recipient_party_id)
        await self._check_items(data.items, shipment.id)
        row = DocumentSet(
            id=new_id(),
            tenant_id=self._ctx.tenant_id,
            name=data.name,
            shipment_id=shipment.id,
            purpose=data.purpose.value,
            lc_id=data.lc_id,
            recipient_party_id=data.recipient_party_id,
            status=DocumentSetStatus.DRAFT.value,
            note=data.note,
            version=1,
            created_by=self._ctx.actor_id,
            updated_by=self._ctx.actor_id,
        )
        row = await self._r.sets.add(row)
        await self._r.sets.replace_items(row.id, item_rows(self._ctx.tenant_id, row.id, data.items))
        read = await self._fresh(row)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=T["created"].format(name=row.name)[:500],
            changes=changes_between({}, _snapshot(read)),
        )
        await self._event(row, "document_set.created", items=len(read.items))
        return read

    async def update(
        self, set_id: uuid.UUID, data: DocumentSetUpdate, *, expected_version: int
    ) -> DocumentSetRead:
        row = await self._writable(set_id)
        ensure_version(expected_version, row.version)
        before = (await self._reads([row]))[0]
        sent = data.model_fields_set
        if "lc_id" in sent or "recipient_party_id" in sent:
            await self._check_refs(
                lc_id=data.lc_id if "lc_id" in sent else None,
                recipient_party_id=(
                    data.recipient_party_id if "recipient_party_id" in sent else None
                ),
            )
        if data.items is not None:
            await self._check_items(data.items, row.shipment_id)
        if data.name is not None:
            row.name = data.name
        if data.purpose is not None:
            row.purpose = data.purpose.value
        if "lc_id" in sent:
            row.lc_id = data.lc_id
        if "recipient_party_id" in sent:
            row.recipient_party_id = data.recipient_party_id
        if "note" in sent:
            row.note = data.note
        if data.items is not None:
            await self._r.sets.replace_items(
                row.id, item_rows(self._ctx.tenant_id, row.id, data.items)
            )
        after = await self._fresh(row)
        changes = changes_between(_snapshot(before), _snapshot(after))
        if not changes:
            return after
        if row.status != DocumentSetStatus.DRAFT.value and any(f in changes for f in _COVER_FIELDS):
            # The merged file no longer shows the set: merge again before sending.
            changes["status"] = {"from": row.status, "to": DocumentSetStatus.DRAFT.value}
            row.status = DocumentSetStatus.DRAFT.value
        row.version += 1
        row.updated_by = self._ctx.actor_id
        after = await self._fresh(row)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=T["updated"].format(name=row.name)[:500],
            changes=changes,
        )
        await self._event(row, "document_set.updated", fields=sorted(changes))
        return after

    async def merge(self, set_id: uuid.UUID, *, expected_version: int) -> DocumentSetRead:
        row = await self._writable(set_id)
        ensure_version(expected_version, row.version)
        items = (await self._r.sets.items([row.id])).get(row.id, [])
        self._check_mergeable(row, items)
        await self._refuse_cost_bearing([r.document.id for r in items])
        shipment_ref = (await self._r.sets.shipment_refs([row.shipment_id])).get(
            row.shipment_id, ""
        )
        files: list[bytes] = []
        page_counts: list[int] = []
        try:
            for r in items:
                data = await self._storage.get(self._ctx, r.document.storage_key)
                files.append(data)
                # The queue can still be rendering previews. Count the exact version being merged.
                page_counts.append(
                    r.document.page_count or await self._renderer.pdf_page_count(data)
                )
            cover = await self._cover(row, shipment_ref, items, page_counts)
            merged = await self._renderer.merge_pdfs([cover, *files])
        except RenderError as exc:
            raise _unprocessable("set_merge_failed", T["merge_failed"].format(detail=exc)) from exc
        stored = await self._documents.store_generated(
            GeneratedFile(
                document_type_code=DOCUMENT_SET_TYPE,
                data=merged,
                mime_type=PDF,
                filename=merged_filename(row.name),
                doc_number=row.name[:100],
                shipment_id=row.shipment_id,
                # The set's own lineage: every merge of this set is a version of the first one.
                own_lineage=True,
                lineage_document_id=row.merged_document_id,
            )
        )
        before = {
            "status": row.status,
            "merged_document_id": str(row.merged_document_id) if row.merged_document_id else None,
        }
        row.merged_document_id = stored.document.id
        row.merged_at = clock.now()
        row.status = DocumentSetStatus.MERGED.value
        row.version += 1
        row.updated_by = self._ctx.actor_id
        read = await self._fresh(row)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=T["merged"].format(name=row.name)[:500],
            changes=changes_between(
                before,
                {"status": row.status, "merged_document_id": str(row.merged_document_id)},
            ),
        )
        await self._event(
            row,
            "document_set.merged",
            merged_document_id=str(stored.document.id),
            items=len(items),
        )
        return read

    async def send(self, set_id: uuid.UUID, data: DocumentSetSend) -> OutboundMessageRead:
        row = await self._writable(set_id)
        if data.channel is DocumentSetChannel.PORTAL:
            raise _unprocessable(
                "channel_unavailable",
                T["channel_unavailable"].format(channel=data.channel.value),
                field="channel",
            )
        merged = (
            (await self._r.sets.documents([row.merged_document_id])).get(row.merged_document_id)
            if row.merged_document_id is not None
            else None
        )
        if (
            row.status not in _SENDABLE
            or merged is None
            or not merged.is_current
            or merged.archived_at is not None
        ):
            raise _conflict("set_not_merged", T["not_merged"])
        items = (await self._r.sets.items([row.id])).get(row.id, [])
        if any(not r.document.is_current or r.document.archived_at for r in items):
            # An item was replaced or archived since the merge: the file shows an old version.
            raise _conflict("set_not_merged", T["not_merged"])
        await self._refuse_cost_bearing([r.document.id for r in items])
        ref = (await self._r.sets.shipment_refs([row.shipment_id])).get(row.shipment_id, "")
        names = ", ".join(document_label(r.document) for r in items)
        note = T["send_note"].format(note=data.note) if data.note else ""
        channel = MessageChannel(data.channel.value)
        sent = await self._messages.send(
            MessageCreate(
                subject_type=SubjectType.SHIPMENT,
                subject_id=row.shipment_id,
                channel=channel,
                party_id=data.recipient_party_id,
                contact_ids=data.recipient_contact_ids,
                subject=(
                    T["send_subject"].format(name=row.name, ref=ref)[:300]
                    if channel is MessageChannel.EMAIL
                    else None
                ),
                body=T["send_body"].format(name=row.name, ref=ref, documents=names, note=note)[
                    :20_000
                ],
                document_ids=[merged.id],
                confirm_first_contact=data.confirm_first_contact,
            )
        )
        before = {
            "status": row.status,
            "recipient_party_id": str(row.recipient_party_id) if row.recipient_party_id else None,
            "approval_id": str(row.approval_id) if row.approval_id else None,
        }
        row.status = DocumentSetStatus.SENT.value
        row.approval_id = sent.approval_id
        row.recipient_party_id = data.recipient_party_id
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._r.sets.flush()
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.SEND,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=T["sent"].format(name=row.name, party=sent.party_name or "")[:500],
            changes=changes_between(
                before,
                {
                    "status": row.status,
                    "recipient_party_id": str(row.recipient_party_id),
                    "approval_id": str(row.approval_id),
                },
            ),
        )
        await self._event(
            row,
            "document_set.sent",
            message_id=str(sent.id),
            merged_document_id=str(merged.id),
            channel=channel.value,
        )
        return sent

    async def archive(self, set_id: uuid.UUID, *, expected_version: int) -> None:
        row = await self._writable(set_id)
        ensure_version(expected_version, row.version)
        now = clock.now()
        row.archived_at = now
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._r.sets.flush()
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.ARCHIVE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=T["archived_audit"].format(name=row.name)[:500],
            changes={"archived_at": {"from": None, "to": now.isoformat()}},
        )
        await self._event(row, "document_set.archived")

    # ================================================================ reads

    async def get(self, set_id: uuid.UUID) -> DocumentSetRead:
        row = await self._r.sets.get_one(set_id)
        if row is None:
            raise NotFoundError(T["not_found"])
        return (await self._reads([row]))[0]

    async def list(
        self, *, shipment_id: uuid.UUID | None, cursor: str | None, limit: int | None
    ) -> Page[DocumentSetRead]:
        rows, next_cursor = await self._r.sets.search(
            shipment_id=shipment_id, cursor=cursor, limit=limit
        )
        return Page(items=await self._reads(rows), next_cursor=next_cursor)

    # ================================================================ helpers

    async def _writable(self, set_id: uuid.UUID) -> DocumentSet:
        row = await self._r.sets.get_one(set_id, lock=True)
        if row is None:
            raise NotFoundError(T["not_found"])
        if row.archived_at is not None:
            raise _conflict("set_archived", T["archived"])
        return row

    async def _check_refs(
        self, *, lc_id: uuid.UUID | None, recipient_party_id: uuid.UUID | None
    ) -> None:
        if lc_id is not None and await self._r.sets.lc(lc_id) is None:
            raise _unprocessable("set_lc_not_found", T["lc_not_found"], field="lc_id")
        if (
            recipient_party_id is not None
            and await self._r.sets.live_party(recipient_party_id) is None
        ):
            raise _unprocessable(
                "recipient_not_found", T["recipient_not_found"], field="recipient_party_id"
            )

    async def _check_items(
        self, items: Sequence[DocumentSetItemIn], shipment_id: uuid.UUID
    ) -> None:
        check_items(items)
        documents = await self._r.sets.documents([i.document_id for i in items])
        foreign = foreign_documents(items, documents, shipment_id)
        if foreign:
            raise _unprocessable(
                "set_document_foreign",
                T["document_foreign"].format(count=len(foreign)),
                document_ids=[str(d) for d in foreign],
            )
        await self._refuse_cost_bearing([i.document_id for i in items])

    async def _refuse_cost_bearing(self, document_ids: Sequence[uuid.UUID]) -> None:
        """Documents that show supplier costs (ADR 0025) never go into a set: the merged file is
        an ordinary shipment document that roles without cost visibility can read and send
        (422 `set_document_cost_bearing`)."""
        costly = await self._r.sets.cost_bearing(document_ids)
        if costly:
            raise _unprocessable(
                "set_document_cost_bearing",
                T["document_cost_bearing"].format(count=len(costly)),
                document_ids=[str(d) for d in document_ids if d in costly],
            )

    @staticmethod
    def _check_mergeable(row: DocumentSet, items: Sequence[ItemRow]) -> None:
        """Bank presentations only with finalised documents (409 `set_has_drafts`); every file
        still the live current version (409 `set_item_outdated`) and a PDF (409
        `set_item_not_pdf`)."""
        if row.purpose == DocumentSetPurpose.BANK_PRESENTATION.value:
            drafts = [r.document for r in items if not is_final(r.document)]
            if drafts:
                raise _conflict(
                    "set_has_drafts",
                    T["has_drafts"].format(documents=_names(drafts)),
                    document_ids=[str(d.id) for d in drafts],
                )
        outdated = [
            r.document for r in items if not r.document.is_current or r.document.archived_at
        ]
        if outdated:
            raise _conflict(
                "set_item_outdated",
                T["item_outdated"].format(documents=_names(outdated)),
                document_ids=[str(d.id) for d in outdated],
            )
        not_pdf = [r.document for r in items if r.document.mime_type != PDF]
        if not_pdf:
            raise _conflict(
                "set_item_not_pdf",
                T["item_not_pdf"].format(documents=_names(not_pdf)),
                document_ids=[str(d.id) for d in not_pdf],
            )

    async def _cover(
        self,
        row: DocumentSet,
        shipment_ref: str,
        items: Sequence[ItemRow],
        page_counts: Sequence[int],
    ) -> bytes:
        lc = await self._r.sets.lc(row.lc_id) if row.lc_id is not None else None
        recipient = (
            (await self._r.sets.party_names([row.recipient_party_id])).get(row.recipient_party_id)
            if row.recipient_party_id is not None
            else None
        )
        html = cover_html(
            name=row.name,
            shipment_ref=shipment_ref,
            purpose=DocumentSetPurpose(row.purpose),
            lc_number=lc.lc_number if lc is not None else None,
            recipient=recipient,
            rows=[
                CoverRow(
                    position=r.item.position,
                    document=document_label(r.document),
                    number=r.document.doc_number or "",
                    originals=r.item.originals,
                    copies=r.item.copies,
                    pages=str(count),
                )
                for r, count in zip(items, page_counts, strict=True)
            ],
        )
        try:
            rendered = await self._pdf.render(html)
        except PdfRenderError as exc:
            log.warning("cover_render_failed", tenant_id=str(self._ctx.tenant_id), error=str(exc))
            raise UpstreamUnavailableError(
                T["pdf_unavailable"], details={"code": "pdf_unavailable"}
            ) from exc
        if not rendered.is_pdf:
            # The HTML-only renderer (no Pango on this machine): nothing to merge into.
            raise UpstreamUnavailableError(
                T["pdf_unavailable"], details={"code": "pdf_unavailable"}
            )
        return rendered.data

    async def _fresh(self, row: DocumentSet) -> DocumentSetRead:
        await self._r.sets.flush()
        await self._r.sets.refresh(row)
        return (await self._reads([row]))[0]

    async def _reads(self, rows: Sequence[DocumentSet]) -> builtins.list[DocumentSetRead]:
        if not rows:
            return []
        items = await self._r.sets.items([r.id for r in rows])
        if not self._costs_visible:
            hidden = await self._r.sets.cost_bearing(
                [i.document.id for set_items in items.values() for i in set_items]
            )
            if hidden:
                items = {
                    sid: [i for i in set_items if i.document.id not in hidden]
                    for sid, set_items in items.items()
                }
        refs = await self._r.sets.shipment_refs(list({r.shipment_id for r in rows}))
        parties = await self._r.sets.party_names(
            list({r.recipient_party_id for r in rows if r.recipient_party_id is not None})
        )
        flags = await self.staleness_flags(  # --- #681 reissue
            [i.document.id for set_items in items.values() for i in set_items]
        )
        return [
            _read(
                r,
                refs.get(r.shipment_id, ""),
                parties.get(r.recipient_party_id) if r.recipient_party_id else None,
                items.get(r.id, []),
                flags,
            )
            for r in rows
        ]

    # --- #681 reissue (ADR 0711)
    async def staleness_flags(
        self, document_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[bool, builtins.list[str]]]:
        """`(out_of_date, changed_fields)` of the generated documents among these documents."""
        return await self._r.sets.staleness_flags(document_ids)

    async def begin_reissue(
        self, set_id: uuid.UUID, *, expected_version: int
    ) -> tuple[DocumentSet, builtins.list[ItemRow]]:
        """Lock the set, check the version, and give its items in position order."""
        row = await self._writable(set_id)
        ensure_version(expected_version, row.version)
        items = (await self._r.sets.items([row.id])).get(row.id, [])
        return row, items

    async def finish_reissue(
        self,
        row: DocumentSet,
        items: Sequence[ItemRow],
        swaps: dict[uuid.UUID, uuid.UUID],
    ) -> DocumentSetRead:
        """Replace each swapped item's document (position, originals and copies stay), put the set
        back to draft and record the update."""
        before = (await self._reads([row]))[0]
        rows = [
            DocumentSetItem(
                tenant_id=self._ctx.tenant_id,
                set_id=row.id,
                document_id=swaps.get(r.document.id, r.document.id),
                position=r.item.position,
                originals=r.item.originals,
                copies=r.item.copies,
            )
            for r in items
        ]
        await self._r.sets.replace_items(row.id, rows)
        changes = changes_between(_snapshot(before), _snapshot(await self._fresh(row)))
        if row.status != DocumentSetStatus.DRAFT.value:
            changes["status"] = {"from": row.status, "to": DocumentSetStatus.DRAFT.value}
            row.status = DocumentSetStatus.DRAFT.value
        row.version += 1
        row.updated_by = self._ctx.actor_id
        after = await self._fresh(row)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=copy.REISSUE["set_audit"].format(count=len(swaps), name=row.name)[:500],
            changes=changes,
        )
        await self._event(row, "document_set.updated", fields=sorted(changes), reissued=len(swaps))
        return after

    # --- end #681 reissue

    async def _event(self, row: DocumentSet, type_: str, **extra: Any) -> None:
        await self._r.events.append(
            self._ctx,
            type=type_,
            subject_type=SUBJECT,
            subject_id=row.id,
            payload={
                "name": row.name,
                "shipment_id": str(row.shipment_id),
                "purpose": row.purpose,
                "status": row.status,
                **extra,
            },
        )


def _names(documents: Sequence[Document]) -> str:
    return ", ".join(
        f"{document_label(d)} {d.doc_number}" if d.doc_number else document_label(d)
        for d in documents
    )


def _read(
    row: DocumentSet,
    shipment_ref: str,
    recipient_name: str | None,
    items: Sequence[ItemRow],
    flags: dict[uuid.UUID, tuple[bool, builtins.list[str]]] | None = None,
) -> DocumentSetRead:
    flags = flags or {}  # --- #681 reissue
    return DocumentSetRead(
        id=row.id,
        name=row.name,
        shipment_id=row.shipment_id,
        shipment_ref=shipment_ref,
        purpose=DocumentSetPurpose(row.purpose),
        lc_id=row.lc_id,
        recipient_party_id=row.recipient_party_id,
        recipient_name=recipient_name,
        items=[
            DocumentSetItemRead(
                document_id=r.document.id,
                document_type_code=r.document.document_type_code,
                doc_number=r.document.doc_number,
                position=r.item.position,
                originals=r.item.originals,
                copies=r.item.copies,
                page_count=r.document.page_count,
                final=is_final(r.document),
                out_of_date=flags.get(r.document.id, (False, []))[0],  # --- #681 reissue
                changed_fields=flags.get(r.document.id, (False, []))[1],
            )
            for r in items
        ],
        status=DocumentSetStatus(row.status),
        merged_document_id=row.merged_document_id,
        merged_at=row.merged_at,
        approval_id=row.approval_id,
        note=row.note,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
        archived_at=row.archived_at,
    )


def _snapshot(read: DocumentSetRead) -> dict[str, Any]:
    return {
        "name": read.name,
        "purpose": read.purpose.value,
        "lc_id": str(read.lc_id) if read.lc_id else None,
        "recipient_party_id": str(read.recipient_party_id) if read.recipient_party_id else None,
        "note": read.note,
        "items": item_key([(i.document_id, i.originals, i.copies) for i in read.items]),
    }
