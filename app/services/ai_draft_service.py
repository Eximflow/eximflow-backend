"""Draft with AI (ADR 0456 "Draft with AI"; #94; screen AI-09).

A person editing a form asks for a draft from a source (an inbox message, a document's page words,
pasted text, or the enquiry the quotation is for). The service:

1. checks access to the subject, the source and `current.customer_id`, and loads the source, in
   one short transaction;
2. calls the quarantined `FormDraftReader` outside any transaction, with the output schema
   narrowed to the kind's read paths and the offered source refs;
3. keeps a model value only when its quote is in the source and it parses (`app.ai.drafts.checks`);
   resolves references, products and prices from records (never from the model); never offers a
   path the person already filled; validates the whole form with the kind's create schema;
4. writes the `ai_drafts` row, the `ai_drafts` meter record and event `ai_draft.offered` in a
   second short transaction. Nothing is written to the record itself: the person saves the form.

`outcome` records what the person did with the draft (not gated by the AI switch).

#604 adds the `message` kind (the composer's subject and text, written by the model and checked
by `checks.check_generated`; the channel is trusted context, WhatsApp has no subject) and scans:
a document with no words is OCR'd page by page (verified evidence with boxes), and when OCR is
off or finds nothing a vision model reads the page images (`verified=False`, confidence capped).
A message is never drafted from a scan. The event says which `source_mode` ran.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Final, Literal

from pydantic import JsonValue

from app.ai.drafts import checks
from app.ai.drafts.checks import Evidence, Gap, Offer, SourceBlock
from app.ai.drafts.kinds import KINDS, DraftKind, KindSpec, Resolver, generic, spec_for
from app.ai.readers.form_draft import (
    MAX_VISION_PAGES,
    FormDraftReader,
    FormDraftVisionReader,
    draft_input,
    output_type_for,
    vision_input,
)
from app.ai.readers.hs_suggest import HsSuggestReader, suggest_input
from app.ai.router.router import RouterResult
from app.ai.schemas.form_draft import FormDraft
from app.ai.schemas.hs_suggestions import HsSuggestion
from app.clients.embeddings.base import EmbeddingError
from app.clients.ocr.base import OcrEngine, OcrError, OcrUnavailableError
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.access_policy import AccessPolicy, FieldClass, SensitiveResource, field_visible
from app.core.ai_assist_constants import AIDraftStatus
from app.core.constants import AIRunStatus, TradeDirection
from app.core.evidence import WordBox
from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
    UpstreamUnavailableError,
)
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.order_constants import IncotermCode, PriceSource
from app.core.permissions import Permission
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.db.session import DbSession, SessionMaker, tenant_session
from app.models.ai_draft import AIDraft
from app.packs.registry import get_pack
from app.repositories.activity import EventRepository
from app.repositories.ai_draft import (
    AIDraftRepository,
    DraftSourceRepository,
    InvoiceFacts,
    MessageFacts,
    OrderFacts,
    QuotationLineFacts,
    RequirementFacts,
    ShipmentFacts,
)
from app.repositories.intake import CatalogueItem, IntakeRepositories
from app.repositories.letter_of_credit import LCTradeRepository
from app.repositories.product_catalog import CatalogReferenceRepository
from app.repositories.reference import TariffRepository
from app.repositories.subjects import SubjectRepository
from app.schemas.ai_draft import (
    AIDraftCreate,
    AIDraftKindRead,
    AIDraftOutcome,
    AIDraftRead,
    DraftEvidenceRead,
    DraftFieldRead,
    DraftKindFieldRead,
    DraftMissingRead,
    DraftRunRead,
)
from app.schemas.price_list import PriceLookupQuery, PriceMatchRead
from app.services.ai_usage_emitters import ai_draft
from app.services.ai_usage_service import UsageMeter
from app.services.cost_visibility import costs_hidden
from app.services.dg_requirement_draft import dg_values, requirement_values
from app.services.document_render_service import words_from_json
from app.services.lc_application_draft import ImportPOFacts, import_po_terms, load_import_po
from app.services.payments.money import fits_minor_unit, fmt
from app.services.price_list_service import PriceListService
from app.services.product_index_service import ProductIndexService
from app.services.requirement_analysis_service import SEMANTIC_MIN_SCORE, exact_match
from app.services.shipment_draft import (
    booking_parties,
    packing_rows,
    port_times,
    shipment_lines,
)
from app.services.subject_access import SubjectAccess
from app.services.tariff_lookup_service import refused_codes
from app.validators.dg import SAMPLE_DG_TABLE, DgTable
from app.validators.hs import format_hs_code, normalize_hs_code

log = get_logger(__name__)

WORKFLOW = "ai_drafts"
SUBJECTS = frozenset(
    {
        SubjectType.REQUIREMENT,
        SubjectType.DOCUMENT,
        SubjectType.PARTY,
        SubjectType.QUOTATION,
        SubjectType.SALES_ORDER,
    }
)
# #96: the order kinds take their own subjects; the others keep the #94 set.
_KIND_SUBJECTS: dict[DraftKind, frozenset[SubjectType]] = {
    DraftKind.SALES_ORDER: frozenset(
        {SubjectType.QUOTATION, SubjectType.PARTY, SubjectType.DOCUMENT}
    ),
    DraftKind.PURCHASE_ORDER: frozenset(
        {SubjectType.SALES_ORDER, SubjectType.PARTY, SubjectType.DOCUMENT}
    ),
    # #97: a product sheet is a document (or pasted text); no record is a product's subject.
    DraftKind.PRODUCT: frozenset({SubjectType.DOCUMENT}),
    # #200: an LC application is for an import purchase order (ADR 0397).
    DraftKind.LC_APPLICATION: frozenset({SubjectType.PURCHASE_ORDER, SubjectType.DOCUMENT}),
    # #693: a certificate is a document (or pasted text); the company profile has no subject.
    DraftKind.REGISTRATION: frozenset({SubjectType.DOCUMENT}),
    DraftKind.COMPANY_PROFILE: frozenset(),
    # #694: a booking or packing list is drafted for a shipment (ports, lines, current booking).
    DraftKind.SHIPMENT_BOOKING: frozenset({SubjectType.SHIPMENT}),
    DraftKind.PACKING_LIST: frozenset({SubjectType.SHIPMENT}),
    # #695: DG data is drafted for its product; a document requirement for its buyer.
    DraftKind.PRODUCT_DG: frozenset({SubjectType.PRODUCT}),
    DraftKind.PARTY_DOCUMENT_REQUIREMENTS: frozenset({SubjectType.PARTY}),
    # #697: a note for its invoice (the form's currency) or from a document; a price list from a
    # document. #878: a note from a receipt (a short payment: the amount from the record).
    DraftKind.CREDIT_NOTE: frozenset(
        {SubjectType.INVOICE, SubjectType.DOCUMENT, SubjectType.PAYMENT}
    ),
    DraftKind.PRICE_LIST: frozenset({SubjectType.DOCUMENT}),
    # --- #878: a cost sheet or the buyer's response for its quotation (or from a document).
    DraftKind.COST_SHEET: frozenset({SubjectType.QUOTATION, SubjectType.DOCUMENT}),
    DraftKind.COUNTER_OFFER: frozenset({SubjectType.QUOTATION, SubjectType.DOCUMENT}),
}
# --- #878: the kinds whose lines map to the quotation's own lines, and the line-id field.
_QUOTATION_LINE_PATH: dict[DraftKind, str] = {
    DraftKind.COST_SHEET: "quotation_line_id",
    DraftKind.COUNTER_OFFER: "line_id",
}
# Explicit (#697): not derived from `_KIND_SUBJECTS`, which now holds non-order kinds too.
_ORDER_KINDS = frozenset({DraftKind.SALES_ORDER, DraftKind.PURCHASE_ORDER})
# #697: the record kind a draft kind needs write access to, checked before anything is read (the
# route gate stays `trade:write`).
_KIND_WRITE: dict[DraftKind, SubjectType] = {
    DraftKind.CREDIT_NOTE: SubjectType.INVOICE,  # finance:write
    DraftKind.PRICE_LIST: SubjectType.PRICE_LIST,  # master:write
}
# --- #97 product: the facts sent to `hs_suggest`, the confidence cap and the suggestions kept.
_HS_FACT_PATHS = (
    "name",
    "description",
    "technical_name",
    "cas_number",
    "grade",
    "customs_description",
)
_HS_TEXT_PATHS = ("name", "description")
HS_MAX_CONFIDENCE = 0.7
_COUNTRY_CODE = re.compile(r"^[A-Za-z]{2}$")
_QUOTATION_TERMS = ("currency", "incoterm", "incoterm_place", "payment_terms")
PriceListFactory = Callable[[DbSession], Awaitable[PriceListService]]
MAX_SCAN_PAGES = MAX_VISION_PAGES
SourceMode = Literal["text", "ocr", "vision"]


# --- #879: the permissions that may draft at least one kind (the routes' gate).
DRAFT_PERMISSIONS: Final = frozenset(spec.permission for spec in KINDS.values())


def kinds(permissions: frozenset[Permission] | None = None) -> list[AIDraftKindRead]:
    """The kinds with their form paths, in `KINDS` order: every kind when `permissions` is None,
    else only those whose save permission the set holds (#879)."""
    return [
        AIDraftKindRead(
            kind=spec.kind,
            label=copy.AI_DRAFTS[spec.label],
            fields=[
                DraftKindFieldRead(path=p, label=copy.AI_DRAFT_FIELDS[key])
                for p, key in spec.form_fields
            ],
        )
        for spec in KINDS.values()
        if permissions is None or spec.permission in permissions
    ]


def _kind_forbidden(spec: KindSpec | None, kind: str = "") -> AppError:
    """403 `draft_kind_forbidden` (#879): the caller cannot save this kind's form, or the kind is
    not one `KINDS` knows (a stored draft of a retired kind: refused, never skipped)."""
    return PermissionDeniedError(
        copy.AI_DRAFTS["kind_forbidden"],
        details={"code": "draft_kind_forbidden"},
        context={
            "kind": spec.kind.value if spec is not None else kind,
            "permission": spec.permission.value if spec is not None else None,
        },
    )


@dataclass(frozen=True, slots=True)
class _Scan:
    """A rendered document with no words on any page: its page images to OCR or read."""

    document_id: uuid.UUID
    filename: str
    pages: tuple[tuple[int, str], ...]  # (page number, image key)


@dataclass(slots=True)
class _HsRun:
    """What `hs_suggest` gave (#97), checked against the source but not yet against the pack:
    `state` is `ok`, `unavailable` (deferred, failed, no reader) or `no_text` (the draft kept no
    product name or description to ask about). A suggestion's evidence is its verified quote."""

    state: Literal["ok", "unavailable", "no_text", "disabled", "bad_country"]
    country: str
    vision: bool = False  # read from a scan by the vision model: confidence is capped
    suggestions: list[tuple[HsSuggestion, Evidence | None]] = field(default_factory=list)
    fact_paths: frozenset[str] = frozenset()


@dataclass(slots=True)
class _Loaded:
    blocks: list[SourceBlock] = field(default_factory=list)
    scan: _Scan | None = None
    message: MessageFacts | None = None  # body read from storage outside the transaction
    message_extra: list[SourceBlock] = field(default_factory=list)
    requirement: RequirementFacts | None = None
    customer: tuple[uuid.UUID, str] | None = None  # from the requirement subject
    catalogue: list[CatalogueItem] = field(default_factory=list)
    # --- #96: the quotation (sales order kind) or sales order (purchase order kind) subject,
    # and the party subject (the buyer, or the supplier) with its display name.
    order: OrderFacts | None = None
    party: tuple[uuid.UUID, str] | None = None
    # --- #97: the workspace's country, and the `hs_suggest` outcome (product kind).
    country: str | None = None
    hs: _HsRun | None = None
    # --- #200: the import purchase order an LC application is for.
    import_po: ImportPOFacts | None = None
    # --- #693: the source document (registration kind: `document_id`, record evidence).
    document: tuple[uuid.UUID, str] | None = None
    # --- #694: the shipment subject, and the whole source text (year and day/month order of a
    # time as written).
    shipment: ShipmentFacts | None = None
    source_text: str = ""
    # --- #697: the invoice a credit or debit note is for (its currency guards the amounts).
    invoice: InvoiceFacts | None = None
    # --- #878: the quotation a cost sheet or buyer's response is for, with its lines; and
    # whether a credit note is drafted from a receipt (its amount comes from the invoice).
    quotation: OrderFacts | None = None
    quotation_lines: list[QuotationLineFacts] = field(default_factory=list)
    receipt: bool = False


@dataclass(slots=True)
class _Product:
    item: CatalogueItem
    score: float


def _code(error: type[AppError], key: str, code: str) -> AppError:
    return error(copy.AI_DRAFTS[key], details={"code": code})


def _uuid(value: JsonValue) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _decimal(value: JsonValue) -> Decimal | None:
    if value is None or isinstance(value, bool | list | dict):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _page_block(
    doc_id: uuid.UUID, filename: str, number: int, words: Sequence[WordBox]
) -> SourceBlock | None:
    """A document page as a source block (None when it has no words)."""
    lines: dict[int, list[str]] = {}
    for w in words:
        lines.setdefault(w.line, []).append(w.text)
    text = "\n".join(" ".join(ws) for _, ws in sorted(lines.items()))
    if not text.strip():
        return None
    return SourceBlock(
        f"doc:{doc_id}",
        "document",
        text,
        copy.AI_DRAFTS["source_document"].format(filename=filename, page=number),
        page=number,
        words=tuple(words),
        document_id=str(doc_id),
    )


def _channel(current: dict[str, JsonValue] | None) -> str:
    """The composer's channel (trusted): WhatsApp, else email."""
    return "whatsapp" if checks.lookup(current, "channel") == "whatsapp" else "email"


def _message_label(m: MessageFacts) -> str:
    channel = copy.AI_DRAFTS["channel_whatsapp" if m.channel == "whatsapp" else "channel_email"]
    sender = m.from_name or m.from_address or copy.AI_DRAFTS["unknown_sender"]
    date = f"{m.sent_at.day} {m.sent_at:%b}"
    return copy.AI_DRAFTS["source_message"].format(channel=channel, sender=sender, date=date)


class AIDraftService:
    # #695: the DG list UN numbers, classes and packing groups are checked against. The licensed
    # IMDG list is not in the repo yet; until it is injected, `SAMPLE_DG_TABLE` is the only list,
    # so a UN number outside it is `un_number_unknown` (never offered, never guessed).
    _dg_table: DgTable = SAMPLE_DG_TABLE

    def __init__(
        self,
        ctx: TenantContext,
        sessions: SessionMaker,
        *,
        storage: ObjectStorage,
        reader: FormDraftReader,
        products: ProductIndexService | None,
        price_lists: PriceListFactory,
        permissions: frozenset[Permission],
        policy: AccessPolicy | None,
        user_id: uuid.UUID,
        ocr: OcrEngine | None = None,
        vision_reader: FormDraftVisionReader | None = None,
        ocr_languages: str = "eng",
        hs_reader: HsSuggestReader | None = None,
        hs_suggest_enabled: bool = False,
        dg_table: DgTable | None = None,
    ) -> None:
        self._ctx = ctx
        self._sessions = sessions
        self._storage = storage
        self._reader = reader
        self._products = products
        self._price_lists = price_lists
        self._permissions = permissions
        self._policy = policy
        self._user_id = user_id
        self._ocr = ocr
        self._vision_reader = vision_reader
        self._ocr_languages = ocr_languages
        self._hs_reader = hs_reader
        self._hs_enabled = hs_suggest_enabled
        if dg_table is not None:
            self._dg_table = dg_table

    def _access(self, s: DbSession) -> SubjectAccess:
        return SubjectAccess(self._permissions, SubjectRepository(s), policy=self._policy)

    # ------------------------------------------------------------ draft

    async def create(self, data: AIDraftCreate) -> AIDraftRead:
        spec = spec_for(data.kind)
        if spec.permission not in self._permissions:  # --- #879: before any read or model call
            raise _kind_forbidden(spec)
        current = data.current
        channel = _channel(current) if spec.kind is DraftKind.MESSAGE else None
        # A WhatsApp message has no subject: not asked for, not offered, not missing.
        skip = frozenset({"subject"}) if channel == "whatsapp" else frozenset()
        read_paths = [p for p in spec.read_paths() if p not in skip]
        loaded = await self._load(data, spec)
        blocks = await self._blocks(loaded)
        mode: SourceMode = "text"
        images: list[tuple[int, bytes]] = []
        if loaded.scan is not None:
            images = await self._page_images(loaded.scan)
            blocks = await self._ocr_blocks(loaded.scan, images)
            mode = "ocr" if blocks else "vision"
        result: RouterResult[FormDraft]
        if mode == "vision":
            scan = loaded.scan
            if scan is None or self._vision_reader is None:  # pragma: no cover - wired in deps
                raise _code(UnprocessableError, "document_no_text", "document_no_text")
            ref = f"doc:{scan.document_id}"
            result = await self._vision_reader.draft(
                self._ctx,
                vision_input(str(scan.document_id), images, kind=spec.kind.value),
                output_type=output_type_for(read_paths, [ref]),
                instruction=data.instruction,
                workflow=WORKFLOW,
                node=spec.kind.value,
            )
        else:
            result = await self._reader.draft(
                self._ctx,
                draft_input(spec.kind.value, blocks, channel=channel),
                output_type=output_type_for(read_paths, [b.ref for b in blocks]),
                instruction=data.instruction,
                workflow=WORKFLOW,
                node=spec.kind.value,
            )
        if result.status is AIRunStatus.DEFERRED:
            raise _code(UpstreamUnavailableError, "draft_deferred", "draft_deferred")
        if not result.ok or result.output is None:
            raise _code(UnprocessableError, "draft_failed", "draft_failed")
        if mode == "vision" and loaded.scan is not None:
            reading = self._read_vision(spec, result.output, loaded.scan, images, skip)
        else:
            reading = checks.read(spec, result.output, blocks, skip=skip)
        if spec.generated:
            # What the person typed wins, before any check reads the offers (lesson s11).
            reading.offers = {
                p: o
                for p, o in reading.offers.items()
                if not checks.is_filled(current, spec.form_path(p))
            }
            reading.gaps.extend(checks.check_generated(reading.offers, blocks, data.instruction))
        loaded.source_text = "\n".join(
            [
                *(b.text for b in blocks),
                *(e.quote or "" for o in reading.offers.values() for e in o.evidence),
            ]
        )
        matches = await self._match_products(spec, reading, loaded.catalogue, current)
        if Resolver.HS_CODES in spec.resolvers:
            # Outside any transaction, like the draft's own model call.
            loaded.hs = await self._hs_run(spec, reading, loaded, current, blocks, mode)
        async with tenant_session(self._ctx, self._sessions) as s:
            offers, gaps = await self._assemble(spec, reading, matches, loaded, current, s)
            kept, invalid = checks.merge_and_validate(spec.create_schema, current, offers)
            missing = self._missing(spec, [*gaps, *invalid], kept, current)
            draft_id = new_id()
            subject_type = data.subject.type.value if data.subject else None
            subject_id = data.subject.id if data.subject else None
            await AIDraftRepository(s).add(
                AIDraft(
                    id=draft_id,
                    tenant_id=self._ctx.tenant_id,
                    user_id=self._user_id,
                    kind=spec.kind.value,
                    subject_type=subject_type,
                    subject_id=subject_id,
                    ai_run_id=result.run.id,
                    status=AIDraftStatus.OFFERED.value,
                    fields_offered=len(kept),
                )
            )
            if kept:
                await ai_draft(
                    UsageMeter.on(self._ctx, s),
                    draft_id=draft_id,
                    subject_type=subject_type,
                    subject_id=subject_id,
                    ai_run_ids=[result.run.id],
                )
            await EventRepository(s).append(
                self._ctx,
                type="ai_draft.offered",
                subject_type="ai_draft",
                subject_id=draft_id,
                payload={
                    "kind": spec.kind.value,
                    "fields_offered": len(kept),
                    "missing": len(missing),
                    "ai_run_id": str(result.run.id),
                    "source_mode": mode,
                },
            )
        return AIDraftRead(
            draft_id=draft_id,
            kind=spec.kind,
            fields=[self._field(spec, o) for o in kept],
            missing=missing,
            run=DraftRunRead(
                id=result.run.id,
                model=result.model or "unknown",
                prompt_version=result.prompt_version,
            ),
        )

    # ------------------------------------------------------------ source and access

    async def _load(self, data: AIDraftCreate, spec: KindSpec) -> _Loaded:
        out = _Loaded()
        async with tenant_session(self._ctx, self._sessions) as s:
            access = self._access(s)
            repo = DraftSourceRepository(s)
            record_kind = _KIND_WRITE.get(spec.kind)
            if record_kind is not None:
                access.require_kind(record_kind, write=True)
            if spec.kind in _QUOTATION_LINE_PATH:
                # #878: the quotation's own write right, and a cost sheet only for a caller who
                # sees its costs (the `COSTS` gate of `GET /quotations/{id}/cost-sheet`).
                access.require_kind(SubjectType.QUOTATION, write=True)
                policy = self._policy or AccessPolicy.build(self._permissions)
                if spec.kind is DraftKind.COST_SHEET and not field_visible(
                    policy, FieldClass.COST, SensitiveResource.COST_SHEET
                ):
                    raise costs_hidden()
            subject = data.subject
            if subject is not None:
                # The composer works from any record; the form kinds from their own subjects.
                allowed = _KIND_SUBJECTS.get(spec.kind, SUBJECTS - {SubjectType.SALES_ORDER})
                if spec.kind is not DraftKind.MESSAGE and subject.type not in allowed:
                    raise _code(
                        UnprocessableError, "subject_unsupported", "draft_subject_unsupported"
                    )
                await access.require(subject.type, subject.id)
                if subject.type is SubjectType.REQUIREMENT:
                    out.requirement = await repo.requirement(subject.id)
                    if out.requirement is None:  # pragma: no cover - checked by access
                        raise NotFoundError(copy.RECORDS["subject_not_found"])
                if spec.kind is DraftKind.CREDIT_NOTE and subject.type is SubjectType.INVOICE:
                    out.invoice = await repo.invoice(subject.id)
                    if out.invoice is None:  # pragma: no cover - checked by access
                        raise NotFoundError(copy.RECORDS["subject_not_found"])
                if spec.kind is DraftKind.CREDIT_NOTE and subject.type is SubjectType.PAYMENT:
                    await self._load_receipt(access, repo, subject.id, out)
                if spec.kind in _QUOTATION_LINE_PATH and subject.type is SubjectType.QUOTATION:
                    out.quotation = await repo.quotation(subject.id)
                    if out.quotation is None:  # pragma: no cover - checked by access
                        raise NotFoundError(copy.RECORDS["subject_not_found"])
                    out.quotation_lines = await repo.quotation_lines(subject.id)
            customer_id = _uuid(checks.lookup(data.current, "customer_id"))
            if spec.kind in _ORDER_KINDS:
                await self._load_order(access, repo, data, spec, out)
            if spec.kind is DraftKind.QUOTATION:
                if customer_id is not None:
                    await access.require(SubjectType.PARTY, customer_id)
                req = out.requirement
                if req is not None and req.customer_id is not None:
                    name = await repo.party_name(req.customer_id)
                    out.customer = (req.customer_id, name or "")
            if (
                subject is not None
                and subject.type is SubjectType.SHIPMENT
                and (
                    Resolver.PORT_TIMES in spec.resolvers
                    or Resolver.SHIPMENT_LINES in spec.resolvers
                )
            ):
                out.shipment = await repo.shipment(subject.id)
            if Resolver.CATALOGUE in spec.resolvers:
                out.catalogue = await IntakeRepositories(s).lookup.catalogue()
            if Resolver.HS_CODES in spec.resolvers or Resolver.REGISTRATION in spec.resolvers:
                out.country = await repo.workspace_country(self._ctx.tenant_id)
            if (
                Resolver.IMPORT_PO in spec.resolvers
                and subject is not None
                and subject.type is SubjectType.PURCHASE_ORDER
            ):
                out.import_po = await load_import_po(LCTradeRepository(s), subject.id)
            source = data.source
            if source is not None and source.message_id is not None:
                await self._load_message(access, repo, source.message_id, out)
            elif source is not None and source.document_id is not None:
                await self._document(access, repo, source.document_id, spec, out)
            elif source is not None and source.text is not None:
                out.blocks = [
                    SourceBlock("text", "text", source.text, copy.AI_DRAFTS["source_text"])
                ]
            elif out.requirement is not None:
                req = out.requirement
                if req.source_message_id is not None:
                    found = await repo.message(req.source_message_id)
                    if found is not None:
                        await access.require(SubjectType.MESSAGE_THREAD, found.thread_id)
                        out.message = found
                notes = "\n".join(p for p in (req.notes or "", *req.lines) if p).strip()
                if notes:
                    out.message_extra.append(
                        SourceBlock(
                            "manual",
                            "text",
                            notes,
                            copy.AI_DRAFTS["source_enquiry_notes"].format(ref=req.ref),
                        )
                    )
            elif subject is not None and subject.type is SubjectType.DOCUMENT:
                await self._document(access, repo, subject.id, spec, out)
        if not out.blocks and out.message is None and not out.message_extra and out.scan is None:
            raise _code(UnprocessableError, "source_required", "draft_source_required")
        return out

    @staticmethod
    async def _load_receipt(
        access: SubjectAccess, repo: DraftSourceRepository, payment_id: uuid.UUID, out: _Loaded
    ) -> None:
        """#878: a credit note from a receipt is for the one invoice its live allocations settle
        (none or several: 422); that invoice is access-checked like a subject."""
        invoices = await repo.receipt_invoices(payment_id)
        if len(invoices) != 1:
            raise _code(
                UnprocessableError, "receipt_needs_one_invoice", "receipt_needs_one_invoice"
            )
        await access.require(SubjectType.INVOICE, invoices[0])
        out.invoice = await repo.invoice(invoices[0])
        if out.invoice is None:  # pragma: no cover - checked by access
            raise NotFoundError(copy.RECORDS["subject_not_found"])
        out.receipt = True

    async def _load_order(
        self,
        access: SubjectAccess,
        repo: DraftSourceRepository,
        data: AIDraftCreate,
        spec: KindSpec,
        out: _Loaded,
    ) -> None:
        """#96: the order kinds' records. `current.customer_id` / `current.supplier_id` are
        access-checked like a quotation's customer; the subject record and party are read."""
        own = "customer_id" if spec.kind is DraftKind.SALES_ORDER else "supplier_id"
        picked = _uuid(checks.lookup(data.current, own))
        if picked is not None:
            await access.require(SubjectType.PARTY, picked)
        subject = data.subject
        if subject is None:
            return
        if subject.type is SubjectType.QUOTATION:
            out.order = await repo.quotation(subject.id)
        elif subject.type is SubjectType.SALES_ORDER:
            out.order = await repo.sales_order(subject.id)
        elif subject.type is SubjectType.PARTY:
            out.party = (subject.id, await repo.party_name(subject.id) or "")
        if subject.type is not SubjectType.DOCUMENT and out.order is None and out.party is None:
            raise NotFoundError(copy.RECORDS["subject_not_found"])  # pragma: no cover
        if out.order is not None and out.order.customer_id is not None:
            name = await repo.party_name(out.order.customer_id)
            out.customer = (out.order.customer_id, name or "")

    async def _load_message(
        self,
        access: SubjectAccess,
        repo: DraftSourceRepository,
        message_id: uuid.UUID,
        out: _Loaded,
    ) -> None:
        found = await repo.message(message_id)
        if found is None:
            raise NotFoundError(
                copy.AI_DRAFTS["message_not_found"],
                details={"code": "message_not_found"},
                context={"message_id": str(message_id)},
            )
        await access.require(SubjectType.MESSAGE_THREAD, found.thread_id)
        out.message = found

    async def _document(
        self,
        access: SubjectAccess,
        repo: DraftSourceRepository,
        document_id: uuid.UUID,
        spec: KindSpec,
        out: _Loaded,
    ) -> None:
        """One block per page with words (copy of `buyer_po_service._pages`). A document with no
        words on any page is a scan (`out.scan`) for the form kinds; a message is never drafted
        from one (#604)."""
        await access.require(SubjectType.DOCUMENT, document_id)
        doc = await repo.document(document_id)
        if doc is None:  # pragma: no cover - checked by access
            raise NotFoundError(copy.RECORDS["subject_not_found"])
        if doc.render_status != "ready":
            raise _code(ConflictError, "document_not_ready", "document_not_ready")
        out.document = (doc.id, doc.filename)
        pages = await repo.pages(doc.id)
        for number, raw, _ in pages:
            block = _page_block(doc.id, doc.filename, number, words_from_json(raw or []))
            if block is not None:
                out.blocks.append(block)
        if out.blocks:
            return
        if spec.generated:
            raise _code(UnprocessableError, "document_no_text", "document_no_text")
        out.scan = _Scan(
            doc.id,
            doc.filename,
            tuple((number, key) for number, _, key in pages[:MAX_SCAN_PAGES] if key),
        )

    async def _page_images(self, scan: _Scan) -> list[tuple[int, bytes]]:
        """The scan's page PNGs from storage (outside any transaction); 422 when none loads."""
        images: list[tuple[int, bytes]] = []
        for number, key in scan.pages:
            with contextlib.suppress(NotFoundError):
                images.append((number, await self._storage.get(self._ctx, key)))
        if not images:
            raise _code(UnprocessableError, "document_no_text", "document_no_text")
        return images

    async def _ocr_blocks(
        self, scan: _Scan, images: Sequence[tuple[int, bytes]]
    ) -> list[SourceBlock]:
        """OCR words per page as normal document blocks (verified quotes with boxes). Nothing is
        saved to `document_pages`. Copy of `lc_read_service._page_texts`'s loop."""
        blocks: list[SourceBlock] = []
        ocr = self._ocr
        for number, png in images:
            if ocr is None:
                break
            try:
                page = await ocr.recognize(png, languages=self._ocr_languages)
            except OcrUnavailableError:
                ocr = None  # not again for every page
                continue
            except OcrError:
                continue
            block = _page_block(scan.document_id, scan.filename, number, page.word_boxes)
            if block is not None:
                blocks.append(block)
        return blocks

    @staticmethod
    def _read_vision(
        spec: KindSpec,
        output: FormDraft,
        scan: _Scan,
        images: Sequence[tuple[int, bytes]],
        skip: frozenset[str],
    ) -> checks.Reading:
        sent = sorted(n for n, _ in images)[:MAX_VISION_PAGES]
        labels = {
            n: copy.AI_DRAFTS["source_document_image"].format(filename=scan.filename, page=n)
            for n in sent
        }
        return checks.read_vision(
            spec,
            output,
            document_id=str(scan.document_id),
            labels=labels,
            skip=skip,
            unpaged_label=copy.AI_DRAFTS["source_document_image_unpaged"].format(
                filename=scan.filename
            ),
        )

    async def _blocks(self, loaded: _Loaded) -> list[SourceBlock]:
        """The message body from storage (outside any transaction), then the other blocks."""
        blocks = list(loaded.blocks)
        m = loaded.message
        if m is not None:
            body = m.preview
            if m.body_text_key:
                with contextlib.suppress(NotFoundError):
                    raw = await self._storage.get(self._ctx, m.body_text_key)
                    body = raw.decode("utf-8", "replace")
            subject = f"Subject: {m.subject}\n\n" if m.subject else ""
            blocks.append(
                SourceBlock(
                    f"msg:{m.id}",
                    "message",
                    subject + body,
                    _message_label(m),
                    message_id=str(m.id),
                )
            )
        blocks.extend(loaded.message_extra)
        return blocks

    # ------------------------------------------------------------ resolvers (code only)

    async def _match_products(
        self,
        spec: KindSpec,
        reading: checks.Reading,
        catalogue: Sequence[CatalogueItem],
        current: dict[str, JsonValue] | None,
    ) -> dict[str, _Product]:
        """`lines.N.product` text -> a catalogue product (exact SKU/name, else semantic). A line
        whose product the person already picked is not matched."""
        if Resolver.CATALOGUE not in spec.resolvers:
            return {}
        out: dict[str, _Product] = {}
        by_id = {p.id: p for p in catalogue}
        for path, offer in reading.offers.items():
            if generic(path) != "lines.*.product":
                continue
            if checks.is_filled(current, f"lines.{path.split('.')[1]}.product_id"):
                continue
            exact = exact_match(offer.value, catalogue)
            if exact is not None:
                out[path] = _Product(exact, 1.0)
                continue
            hits = []
            if self._products is not None:
                try:
                    hits = await self._products.search(self._ctx, offer.value)
                except EmbeddingError:
                    log.warning("product_search_unavailable")
            live = [h for h in hits if h.product_id in by_id]
            if live and live[0].score >= SEMANTIC_MIN_SCORE:
                out[path] = _Product(by_id[live[0].product_id], round(live[0].score, 4))
        return out

    async def _assemble(
        self,
        spec: KindSpec,
        reading: checks.Reading,
        matches: dict[str, _Product],
        loaded: _Loaded,
        current: dict[str, JsonValue] | None,
        s: DbSession,
    ) -> tuple[list[Offer], list[Gap]]:
        """Read values on their form paths plus what code resolves from records."""
        offers: dict[str, Offer] = {}
        gaps = list(reading.gaps)
        for path, offer in reading.offers.items():
            if generic(path) == "packages.*.line_ref":
                continue  # #694: the shipment line is resolved by code (`shipment_lines`)
            if generic(path) != "lines.*.product":
                offers[spec.form_path(path)] = Offer(
                    spec.form_path(path),
                    offer.value,
                    offer.confidence,
                    offer.evidence,
                    reasoning=offer.reasoning,
                    display=offer.display or offer.value,
                )
                continue
            n = path.split(".")[1]
            match = matches.get(path)
            if match is None:
                offers[f"lines.{n}.description"] = Offer(
                    f"lines.{n}.description",
                    offer.value,
                    offer.confidence,
                    offer.evidence,
                    reasoning=offer.reasoning,
                    display=offer.value,
                )
                if not checks.is_filled(current, f"lines.{n}.product_id"):
                    gaps.append(Gap(f"lines.{n}.product_id", "no_catalogue_match"))
                continue
            conf = round(min(offer.confidence, match.score), 4)
            offers[f"lines.{n}.product_id"] = Offer(
                f"lines.{n}.product_id",
                str(match.item.id),
                conf,
                offer.evidence,
                reasoning=offer.reasoning,
                display=match.item.name,
            )
            offers[f"lines.{n}.description"] = Offer(
                f"lines.{n}.description",
                match.item.name,
                conf,
                offer.evidence,
                display=match.item.name,
            )
        # What the person typed wins: filled paths are dropped before any resolver reads them.
        # #1093: a line-keyed kind's lines follow the source's order, not the form's rows; their
        # filled check waits for `_quotation_lines`, which moves each onto the row of its line id.
        by_key = spec.kind in _QUOTATION_LINE_PATH and Resolver.QUOTATION_LINE in spec.resolvers
        offers = {
            p: o
            for p, o in offers.items()
            if (by_key and generic(p).startswith("lines.")) or not checks.is_filled(current, p)
        }
        if Resolver.QUOTATION_LINE in spec.resolvers:
            gaps = self._quotation_lines(spec, loaded, reading, offers, gaps, current)
            offers = {p: o for p, o in offers.items() if not checks.is_filled(current, p)}
        if spec.amount_patterns():
            gaps.extend(self._amounts(spec, loaded, offers, current))
        if Resolver.TAX_IDS in spec.resolvers:
            gaps.extend(checks.check_tax_ids(offers, current, spec.list_limits["tax_ids"]))
        if Resolver.QUOTATION_PARTIES in spec.resolvers:
            self._parties(loaded, offers)
            offers = {p: o for p, o in offers.items() if not checks.is_filled(current, p)}
        if Resolver.ORDER_PARTIES in spec.resolvers:
            gaps.extend(self._order_parties(spec, loaded, offers, current))
            offers = {p: o for p, o in offers.items() if not checks.is_filled(current, p)}
        if Resolver.PRICE_LIST in spec.resolvers:
            gaps.extend(await self._prices(offers, current, s))
        if Resolver.QUOTED_PRICE in spec.resolvers:
            gaps.extend(
                await self._prices(offers, current, s, quotation=loaded.order, with_source=False)
            )
        if Resolver.COST_PRICE in spec.resolvers:
            gaps.extend(self._cost_prices(loaded, offers, current))
        if Resolver.HS_CODES in spec.resolvers:
            gaps.extend(await self._hs_codes(loaded, offers, current, s))
        if Resolver.IMPORT_PO in spec.resolvers:
            gaps.extend(import_po_terms(loaded.import_po, offers, current))
            offers = {p: o for p, o in offers.items() if not checks.is_filled(current, p)}
        if Resolver.REGISTRATION in spec.resolvers:
            gaps.extend(self._registration(loaded, offers, current))
        if Resolver.BOOKING_PARTIES in spec.resolvers:
            gaps.extend(booking_parties(loaded.shipment, offers, current))
        if Resolver.PORT_TIMES in spec.resolvers:
            gaps.extend(port_times(loaded.shipment, offers, current, loaded.source_text))
        if Resolver.PACKING_ROWS in spec.resolvers:
            gaps.extend(packing_rows(offers, current, spec.list_limits["packages"]))
        if Resolver.SHIPMENT_LINES in spec.resolvers:
            gaps.extend(
                shipment_lines(
                    loaded.shipment, reading.offers, offers, current, spec.list_limits["packages"]
                )
            )
        if Resolver.DG in spec.resolvers:
            gaps.extend(dg_values(offers, current, self._dg_table))
        if Resolver.DOC_TYPE in spec.resolvers:
            gaps.extend(requirement_values(offers, current))
        if Resolver.NO_BANK_DETAILS in spec.resolvers:
            for path, o in list(offers.items()):
                if checks.has_bank_details(o.value):
                    del offers[path]
                    gaps.append(Gap(path, "invalid_value"))
        for o in offers.values():
            if generic(o.path) == "lines.*.quantity":
                n = o.path.split(".")[1]
                unit_value = checks.prefer_current(current, offers, f"lines.{n}.unit")
                if isinstance(unit_value, str) and unit_value:
                    o.display = f"{o.value} {unit_value}"
        return [o for o in offers.values() if not checks.is_filled(current, o.path)], gaps

    @staticmethod
    def _amounts(
        spec: KindSpec,
        loaded: _Loaded,
        offers: dict[str, Offer],
        current: dict[str, JsonValue] | None,
    ) -> list[Gap]:
        """#697: the kinds whose amounts are read from the source. The words that decide money
        (the note's direction, the list's currency) are kept only where a quote writes them; then
        every amount goes through `checks.check_amounts` against the form's currency: the
        invoice's for a note, the person's (else the one read) for a price list. Mutates
        `offers`."""
        gaps: list[Gap] = []
        if spec.kind in _QUOTATION_LINE_PATH:
            return AIDraftService._line_amounts(spec, loaded, offers, current)
        if spec.kind is DraftKind.CREDIT_NOTE:
            if loaded.receipt:
                # #878: from a receipt the amounts are never read from the text.
                offers.pop("amount", None)
                offers.pop("tax_amount", None)
            gaps.extend(checks.check_note_kind(offers))
            invoice = loaded.invoice
            gaps.extend(checks.check_amounts(spec, offers, invoice.currency if invoice else None))
            if loaded.receipt and invoice is not None:
                gaps.extend(AIDraftService._short_payment(invoice, offers, current))
            for path in ("amount", "tax_amount"):
                o = offers.get(path)
                # The note is saved in the invoice's currency: no more decimals than it has.
                if (
                    o is not None
                    and invoice is not None
                    and not fits_minor_unit(Decimal(o.value), invoice.currency)
                ):
                    del offers[path]
                    gaps.append(Gap(path, "invalid_value"))
            # A tax part above the note's amount is a whole-form error the path check can't place.
            amount = _decimal(checks.prefer_current(current, offers, "amount"))
            tax = _decimal(checks.prefer_current(current, offers, "tax_amount"))
            if amount is not None and tax is not None and tax > amount:
                for path in ("amount", "tax_amount"):
                    if offers.pop(path, None) is not None:
                        gaps.append(Gap(path, "invalid_value"))
            return gaps
        gaps.extend(checks.check_written_currency(offers))
        currency = checks.prefer_current(current, offers, "currency")
        gaps.extend(
            checks.check_amounts(spec, offers, currency if isinstance(currency, str) else None)
        )
        # `valid_to` before `valid_from` is a whole-form error the path check cannot place.
        start = checks.prefer_current(current, offers, "valid_from")
        end = checks.prefer_current(current, offers, "valid_to")
        if isinstance(start, str) and isinstance(end, str) and end < start:  # ISO dates
            for path in ("valid_from", "valid_to"):
                if offers.pop(path, None) is not None:
                    gaps.append(Gap(path, "invalid_value"))
        return gaps

    @staticmethod
    def _short_payment(
        invoice: InvoiceFacts, offers: dict[str, Offer], current: dict[str, JsonValue] | None
    ) -> list[Gap]:
        """#878: a credit note from a receipt is a credit for what the receipt left outstanding on
        its invoice, both from the record (owner, 2026-12-09). Mutates `offers`."""
        label = copy.AI_DRAFTS["source_outstanding"].format(ref=invoice.ref or "")
        if not checks.is_filled(current, "kind"):
            offers["kind"] = AIDraftService._record_offer(
                "kind", "credit", "invoice", invoice.id, label, "credit"
            )
        if checks.is_filled(current, "amount"):
            return []
        outstanding = invoice.outstanding_amount
        if outstanding is None or outstanding <= 0:
            return [Gap("amount", "no_short_payment")]
        offers["amount"] = AIDraftService._record_offer(
            "amount",
            str(outstanding),
            "invoice",
            invoice.id,
            label,
            fmt(outstanding, invoice.currency),
        )
        return []

    @staticmethod
    def _line_amounts(
        spec: KindSpec,
        loaded: _Loaded,
        offers: dict[str, Offer],
        current: dict[str, JsonValue] | None,
    ) -> list[Gap]:
        """#878: a cost sheet's or buyer's response's amounts through `checks.check_amounts`. A
        cost is in the line's cost currency (the person's, else one a quote writes unambiguously),
        else the quotation's; a counter price in the quotation's; none known: no currency check.
        Mutates `offers`."""
        gaps: list[Gap] = []
        if spec.kind is DraftKind.COST_SHEET:
            for path in [p for p in offers if generic(p) == "lines.*.cost_currency"]:
                gaps.extend(checks.check_written_currency(offers, path))
        quoted = loaded.quotation.currency if loaded.quotation is not None else None

        def currency_for(path: str) -> str | None:
            if spec.kind is DraftKind.COST_SHEET:
                own = checks.prefer_current(
                    current, offers, f"lines.{path.split('.')[1]}.cost_currency"
                )
                if isinstance(own, str) and own.strip():
                    return own
            return quoted

        gaps.extend(checks.check_amounts(spec, offers, quoted, currency_for))
        return gaps

    def _quotation_lines(
        self,
        spec: KindSpec,
        loaded: _Loaded,
        reading: checks.Reading,
        offers: dict[str, Offer],
        gaps: list[Gap],
        current: dict[str, JsonValue] | None,
    ) -> list[Gap]:
        """#878: each drafted line mapped to the quotation's own line, by the catalogue product
        (offered, or the person's), else by the description (case and spaces ignored); the first
        unused line by `line_no` wins, each used once. A hit offers the line id and the line's
        description with record evidence; no hit (or no quotation) is `no_quotation_line`. The
        catalogue's `product_id` is not a field of these forms: its offers and gaps go. A line id
        the person filled is never replaced. Mutates `offers`; returns the new gaps."""
        name = _QUOTATION_LINE_PATH[spec.kind]
        drafted = sorted({int(p.split(".")[1]) for p in reading.offers if p.startswith("lines.")})
        quotation = loaded.quotation
        used: set[uuid.UUID] = set()
        out = [
            g
            for g in gaps
            if not (generic(g.path) == "lines.*.product_id" and g.reason == "no_catalogue_match")
        ]

        def norm(text: JsonValue) -> str:
            return " ".join(text.split()).casefold() if isinstance(text, str) else ""

        # The person's rows that carry a line id: line id (casefolded) -> row index.
        rows = checks.lookup(current, "lines")
        row_count = len(rows) if isinstance(rows, list) else 0
        keyed: dict[str, int] = {}
        for i in range(row_count):
            value = checks.lookup(current, f"lines.{i}.{name}")
            if isinstance(value, str) and value.strip():
                keyed.setdefault(value.strip().casefold(), i)

        # The drafted line -> the quotation line it is about. When no row carries a line id the
        # person's row n is the target row of draft line n, so its product and description inform
        # the hit as before #1093 (train W). When rows carry line ids the draft's own values only
        # are used: the person's row at the same index may be another line.
        by_index = not keyed
        hits: dict[int, tuple[QuotationLineFacts, float]] = {}
        for n in drafted:
            free = [ln for ln in loaded.quotation_lines if ln.id not in used]
            product = offers.get(f"lines.{n}.product_id")
            product_id = _uuid(product.value) if product is not None else None
            if by_index:
                product_id = _uuid(checks.prefer_current(current, offers, f"lines.{n}.product_id"))
            hit = (
                next((ln for ln in free if ln.product_id == product_id), None)
                if product_id is not None
                else None
            )
            source = product
            if hit is None:
                described = offers.get(f"lines.{n}.description")
                read = reading.offers.get(f"lines.{n}.product")
                wanted = {
                    norm(x)
                    for x in (
                        described.value if described else None,
                        read.value if read else None,
                        checks.lookup(current, f"lines.{n}.description") if by_index else None,
                    )
                }
                wanted.discard("")
                hit = next((ln for ln in free if norm(ln.description) in wanted), None)
                source = described or read
            if hit is None or quotation is None:
                out.append(Gap(f"lines.{n}.{name}", "no_quotation_line"))
                continue
            used.add(hit.id)
            hits[n] = (hit, source.confidence if source is not None else 1.0)

        # #1093: the form row of each drafted line: the person's row holding that line id; a line
        # on no row (or none matched) goes to a new row after theirs. No rows yet: the draft's own
        # order.
        target_row: dict[int, int] = {n: n for n in drafted}
        if row_count:
            fresh = row_count
            # No row carries a line id (an older form, or rows typed by hand): keep the draft's
            # order, as before #1093 (train W).
            for n in drafted if keyed else ():
                found = hits.get(n)
                row = keyed.get(str(found[0].id).casefold()) if found is not None else None
                if row is None:
                    row, fresh = fresh, fresh + 1
                target_row[n] = row

        def moved(path: str) -> str:
            parts = path.split(".")
            if parts[0] != "lines" or len(parts) < 3 or not parts[1].isdigit():
                return path
            parts[1] = str(target_row.get(int(parts[1]), int(parts[1])))
            return ".".join(parts)

        moved_offers = {moved(p): o for p, o in offers.items()}
        for path, o in moved_offers.items():
            o.path = path
        offers.clear()
        offers.update(moved_offers)
        out = [Gap(moved(g.path), g.reason) for g in out]

        for n, (hit, conf) in hits.items():
            assert quotation is not None
            row = target_row[n]
            target = f"lines.{row}.{name}"
            label = copy.AI_DRAFTS["source_quotation_line"].format(
                ref=quotation.ref, line_no=hit.line_no
            )
            display = copy.AI_DRAFTS["quotation_line_display"].format(
                line_no=hit.line_no, description=hit.description
            )
            offers[target] = self._record_offer(
                target, str(hit.id), "quotation", quotation.id, label, display
            )
            offers[target].confidence = conf
            desc_path = f"lines.{row}.description"
            if not checks.is_filled(current, desc_path):
                offers[desc_path] = self._record_offer(
                    desc_path, hit.description, "quotation", quotation.id, label, hit.description
                )
                offers[desc_path].confidence = conf
        for path in [p for p in offers if generic(p) == "lines.*.product_id"]:
            del offers[path]
        return out

    @staticmethod
    def _registration(
        loaded: _Loaded, offers: dict[str, Offer], current: dict[str, JsonValue] | None
    ) -> list[Gap]:
        """#693: the registration's type and number checked by the country's pack, and the source
        document. The country is the person's, else the one read from the certificate, else the
        workspace's; it runs after the filled paths were dropped from the offers, so the
        person's country and type are read first (lesson s11). Mutates `offers`."""
        gaps: list[Gap] = []
        country = checks.prefer_current(current, offers, "country")
        pack = get_pack(country if isinstance(country, str) and country.strip() else loaded.country)
        type_code = checks.prefer_current(current, offers, "type_code")
        known = (
            pack.registration_type(type_code)
            if isinstance(type_code, str) and type_code.strip()
            else None
        )
        if known is None and offers.pop("type_code", None) is not None:
            gaps.append(Gap("type_code", "registration_type_unknown"))
        number = offers.get("number")
        if number is not None:
            # A number is only checked against a type the pack names; without one it is not offered.
            result = pack.validate_registration(known.code, number.value) if known else None
            if known is None:
                del offers["number"]
                gaps.append(Gap("number", "registration_type_unknown"))
            elif result is None or not result.ok or not result.value:
                del offers["number"]
                gaps.append(Gap("number", "registration_invalid"))
            else:
                offers["number"] = replace(number, value=result.value, display=result.value)
        # `valid_to` before `valid_from` is a whole-form error the path check cannot place.
        start = checks.prefer_current(current, offers, "valid_from")
        end = checks.prefer_current(current, offers, "valid_to")
        if isinstance(start, str) and isinstance(end, str) and end < start:  # ISO dates
            for path in ("valid_from", "valid_to"):
                if offers.pop(path, None) is not None:
                    gaps.append(Gap(path, "invalid_value"))
        if loaded.document is not None and not checks.is_filled(current, "document_id"):
            doc_id, filename = loaded.document
            offers["document_id"] = AIDraftService._record_offer(
                "document_id",
                str(doc_id),
                "document",
                doc_id,
                copy.AI_DRAFTS["source_document_record"].format(filename=filename),
                filename,
            )
        return gaps

    @staticmethod
    def _parties(loaded: _Loaded, offers: dict[str, Offer]) -> None:
        req = loaded.requirement
        if req is None:
            return
        evidence = [
            Evidence(
                kind="record",
                source_label=copy.AI_DRAFTS["source_enquiry"].format(ref=req.ref),
                record_type="requirement",
                record_id=str(req.id),
            )
        ]
        offers["requirement_id"] = Offer(
            "requirement_id", str(req.id), 1.0, evidence, display=req.ref
        )
        if loaded.customer is not None:
            cid, name = loaded.customer
            offers["customer_id"] = Offer(
                "customer_id", str(cid), 1.0, evidence, display=name or None
            )

    @staticmethod
    def _record_offer(
        path: str, value: str, record_type: str, record_id: uuid.UUID, label: str, display: str
    ) -> Offer:
        evidence = [
            Evidence(
                kind="record",
                source_label=label,
                record_type=record_type,
                record_id=str(record_id),
            )
        ]
        return Offer(path, value, 1.0, evidence, display=display)

    def _order_parties(
        self,
        spec: KindSpec,
        loaded: _Loaded,
        offers: dict[str, Offer],
        current: dict[str, JsonValue] | None,
    ) -> list[Gap]:
        """#96: ids and terms from records, never from the source. Runs after the filled paths
        were dropped from the offers, so the person's value is read first (lesson s11)."""
        gaps: list[Gap] = []
        order, party = loaded.order, loaded.party
        if spec.kind is DraftKind.SALES_ORDER:
            quotation = order
            label = (
                copy.AI_DRAFTS["source_quotation"].format(ref=quotation.ref) if quotation else ""
            )
            if not checks.is_filled(current, "customer_id"):
                if quotation is not None and quotation.customer_id is not None:
                    name = loaded.customer[1] if loaded.customer else ""
                    offers["customer_id"] = self._record_offer(
                        "customer_id",
                        str(quotation.customer_id),
                        "quotation",
                        quotation.id,
                        label,
                        name,
                    )
                elif party is not None:
                    offers["customer_id"] = self._record_offer(
                        "customer_id",
                        str(party[0]),
                        "party",
                        party[0],
                        copy.AI_DRAFTS["source_party"].format(name=party[1]),
                        party[1],
                    )
            if quotation is not None:
                values = {
                    "currency": quotation.currency,
                    "incoterm": quotation.incoterm,
                    "incoterm_place": quotation.incoterm_place,
                    "payment_terms": quotation.payment_terms,
                }
                for path in _QUOTATION_TERMS:
                    offers.pop(path, None)  # the quotation's value, not the buyer's wording
                    value = values[path]
                    if value and not checks.is_filled(current, path):
                        offers[path] = self._record_offer(
                            path, value, "quotation", quotation.id, label, value
                        )
            return gaps
        # purchase order
        if not checks.is_filled(current, "supplier_id"):
            if party is not None:
                offers["supplier_id"] = self._record_offer(
                    "supplier_id",
                    str(party[0]),
                    "party",
                    party[0],
                    copy.AI_DRAFTS["source_party"].format(name=party[1]),
                    party[1],
                )
            else:
                gaps.append(Gap("supplier_id", "supplier_required"))
        if order is not None and not checks.is_filled(current, "sales_order_id"):
            offers["sales_order_id"] = self._record_offer(
                "sales_order_id",
                str(order.id),
                "sales_order",
                order.id,
                copy.AI_DRAFTS["source_sales_order"].format(ref=order.ref),
                order.ref,
            )
        return gaps

    def _cost_prices(
        self, loaded: _Loaded, offers: dict[str, Offer], current: dict[str, JsonValue] | None
    ) -> list[Gap]:
        """#96: a purchase order line's `unit_price` only from the subject sales order's line cost
        (same product and unit, supplier unset or the chosen one, same currency), and only when
        the caller sees cost and supplier fields there (ADR 0145). Never from the source."""
        lines = sorted({int(p.split(".")[1]) for p in offers if p.startswith("lines.")})
        policy = self._policy or AccessPolicy.build(self._permissions)
        sees = field_visible(
            policy, FieldClass.COST, SensitiveResource.SALES_ORDER
        ) and field_visible(policy, FieldClass.SUPPLIER, SensitiveResource.SALES_ORDER)
        order = loaded.order
        # The person picked another sales order: its costs are not this order's.
        picked = _uuid(checks.lookup(current, "sales_order_id"))
        if order is not None and picked is not None and picked != order.id:
            order = None

        def value(path: str) -> JsonValue:
            return checks.prefer_current(current, offers, path)

        currency = value("currency")
        supplier = _uuid(value("supplier_id"))
        gaps: list[Gap] = []
        for n in lines:
            price_path = f"lines.{n}.unit_price"
            if checks.is_filled(current, price_path):
                continue
            product_id = _uuid(value(f"lines.{n}.product_id"))
            unit = value(f"lines.{n}.unit")
            hit = None
            if sees and order is not None and product_id is not None and currency == order.currency:
                hit = next(
                    (
                        ln
                        for ln in order.lines
                        if ln.product_id == product_id
                        and ln.unit_cost is not None
                        and (ln.supplier_id is None or ln.supplier_id == supplier)
                        and (not isinstance(unit, str) or not unit or ln.unit == unit)
                    ),
                    None,
                )
            if hit is None or hit.unit_cost is None or order is None:
                gaps.append(Gap(price_path, "no_cost_price"))
                continue
            product = offers.get(f"lines.{n}.product_id")
            cost = hit.unit_cost
            offers[price_path] = self._record_offer(
                price_path,
                str(cost),
                "sales_order",
                order.id,
                copy.AI_DRAFTS["source_cost"].format(ref=order.ref),
                f"{order.currency} {cost.normalize():f}",
            )
            if product is not None:
                offers[price_path].confidence = product.confidence
        return gaps

    @staticmethod
    def _quoted(
        quotation: OrderFacts,
        product_id: uuid.UUID,
        unit: JsonValue,
        currency: JsonValue,
        buyer: uuid.UUID | None,
    ) -> Decimal | None:
        """The quotation line's price for this product and unit, when it is in the order's
        currency and for the same buyer (a person's other currency or buyer wins)."""
        if currency != quotation.currency:
            return None
        if buyer is not None and buyer != quotation.customer_id:
            return None
        same = [ln for ln in quotation.lines if ln.product_id == product_id]
        if isinstance(unit, str) and unit:
            same = [ln for ln in same if ln.unit == unit]
        elif len(same) != 1:
            return None
        return same[0].unit_price if same else None

    async def _prices(
        self,
        offers: dict[str, Offer],
        current: dict[str, JsonValue] | None,
        s: DbSession,
        *,
        quotation: OrderFacts | None = None,
        with_source: bool = True,
    ) -> list[Gap]:
        """`unit_price` only from the price list that applies (never from the source). With
        `quotation` (a sales order draft, #96) the quotation's own line price comes first and
        only `unit_price` is offered (an order line has no price source)."""
        lines = sorted(
            {int(p.split(".")[1]) for p in offers if p.startswith("lines.")},
        )
        if not lines:
            return []

        def value(path: str) -> JsonValue:
            return checks.prefer_current(current, offers, path)

        currency = value("currency")
        incoterm_raw = value("incoterm")
        incoterm = (
            IncotermCode(incoterm_raw)
            if isinstance(incoterm_raw, str) and incoterm_raw in IncotermCode
            else None
        )
        buyer = _uuid(value("customer_id"))
        service = await self._price_lists(s)
        gaps: list[Gap] = []
        for n in lines:
            price_path = f"lines.{n}.unit_price"
            if checks.is_filled(current, price_path):
                continue
            product_id = _uuid(value(f"lines.{n}.product_id"))
            if product_id is None:
                gaps.append(Gap(price_path, "no_list_price"))
                continue
            unit = value(f"lines.{n}.unit")
            if quotation is not None:
                quoted = self._quoted(quotation, product_id, unit, currency, buyer)
                if quoted is not None:
                    product = offers.get(f"lines.{n}.product_id")
                    offers[price_path] = self._record_offer(
                        price_path,
                        str(quoted),
                        "quotation",
                        quotation.id,
                        copy.AI_DRAFTS["source_quotation"].format(ref=quotation.ref),
                        f"{quotation.currency} {quoted.normalize():f}",
                    )
                    if product is not None:
                        offers[price_path].confidence = product.confidence
                    continue
            try:
                found = await service.lookup(
                    PriceLookupQuery(
                        product_id=product_id,
                        buyer_id=buyer,
                        quantity=_decimal(value(f"lines.{n}.quantity")),
                        unit=unit if isinstance(unit, str) and unit else None,
                        currency=currency if isinstance(currency, str) and currency else None,
                        incoterm=incoterm,
                    )
                )
            except AppError:
                found = None
            if found is None or found.match is None:
                gaps.append(Gap(price_path, "no_list_price"))
                continue
            self._price_offers(offers, n, found.match, with_source=with_source)
        return gaps

    @staticmethod
    def _price_offers(
        offers: dict[str, Offer], n: int, match: PriceMatchRead, *, with_source: bool = True
    ) -> None:
        product = offers.get(f"lines.{n}.product_id")
        conf = product.confidence if product else 1.0
        evidence = [
            Evidence(
                kind="record",
                source_label=copy.AI_DRAFTS["source_price_list"].format(
                    ref=match.price_list_ref, name=match.price_list_name
                ),
                record_type="price_list",
                record_id=str(match.price_list_id),
            )
        ]
        price = match.unit_price_per_asked_unit or match.unit_price
        rows: list[tuple[str, str, str | None]] = [
            ("unit_price", str(price), f"{match.currency} {price.normalize():f}")
        ]
        if with_source:
            rows += [
                (
                    "price_source",
                    PriceSource.PRICE_LIST.value,
                    copy.AI_DRAFTS["price_source_price_list"],
                ),
                ("price_source_ref", match.source_ref, None),
            ]
        for name, val, display in rows:
            path = f"lines.{n}.{name}"
            offers[path] = Offer(path, val, conf, list(evidence), display=display)

    # ------------------------------------------------------------ HS codes (#97)

    async def _hs_run(
        self,
        spec: KindSpec,
        reading: checks.Reading,
        loaded: _Loaded,
        current: dict[str, JsonValue] | None,
        blocks: Sequence[SourceBlock],
        mode: SourceMode,
    ) -> _HsRun | None:
        """The one `hs_suggest` call, from the product facts the draft kept. None when the person
        already has an `hs_code` (nothing is asked, nothing offered). The person's own
        `hs_country` is the tariff the codes are for, else the workspace's. A suggestion whose
        quote is not in the source is dropped; in a scan read by vision there is no text to
        search, so a quote is not used as evidence there."""
        if checks.is_filled(current, "hs_code"):
            return None
        vision = mode == "vision"
        if not self._hs_enabled:  # AI_HS_SUGGEST_ENABLED (#97): never calls the model
            return _HsRun("disabled", "", vision=vision)
        raw = checks.lookup(current, "hs_country")
        if checks.is_filled(current, "hs_country"):
            # The person's own tariff country: never replaced by a guess.
            if not isinstance(raw, str) or not _COUNTRY_CODE.match(raw.strip()):
                return _HsRun("bad_country", "", vision=vision)
            country = raw.strip().upper()
        else:
            country = (loaded.country or "").upper()
        # What the form would keep (the person's filled paths and invalid values are out).
        offers = [
            o
            for o in (
                Offer(spec.form_path(p), v.value, v.confidence, v.evidence)
                for p, v in reading.offers.items()
            )
            if not checks.is_filled(current, o.path)
        ]
        kept, _ = checks.merge_and_validate(spec.create_schema, current, offers)
        facts = {o.path: o.value for o in kept if o.path in _HS_FACT_PATHS}
        fact_paths = frozenset(facts)
        if not country or not any(p in facts for p in _HS_TEXT_PATHS):
            return _HsRun("no_text", country, vision=vision, fact_paths=fact_paths)
        reader = self._hs_reader
        if reader is None:  # pragma: no cover - wired in deps
            return _HsRun("unavailable", country, vision=vision, fact_paths=fact_paths)
        try:
            result = await reader.suggest(
                self._ctx,
                suggest_input(facts, country),
                workflow=WORKFLOW,
                node="hs_suggest",
            )
        except AppError:
            log.warning("hs_suggest_unavailable")
            return _HsRun("unavailable", country, vision=vision, fact_paths=fact_paths)
        if result.status is AIRunStatus.DEFERRED or not result.ok or result.output is None:
            return _HsRun("unavailable", country, vision=vision, fact_paths=fact_paths)
        run = _HsRun("ok", country, vision=vision, fact_paths=fact_paths)
        for suggestion in result.output.suggestions:
            if suggestion.quote is None or vision:
                run.suggestions.append((suggestion, None))
                continue
            found = next(
                (
                    ev
                    for b in blocks
                    if (ev := checks.locate(suggestion.quote, b.ref, b.page, blocks)) is not None
                ),
                None,
            )
            if found is not None:
                run.suggestions.append((suggestion, found))
        return run

    @staticmethod
    async def _hs_reference(
        s: DbSession, country: str, codes: list[str]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Our 4-digit headings and the country's national tariff lines among `codes`, each with
        its description."""
        headings = await DraftSourceRepository(s).hs_headings(sorted({c[:4] for c in codes}))
        lines = await CatalogReferenceRepository(s).tariff_lines(country, codes)
        return headings, {code: line.description for code, line in lines.items()}

    @staticmethod
    async def _hs_refused(s: DbSession, country: str, codes: list[str]) -> set[str]:
        """The codes our dated tariff data shows are not in force today (ADR 0084 amendment)."""
        return await refused_codes(TariffRepository(s), country, codes, clock.now().date())

    async def _hs_codes(
        self,
        loaded: _Loaded,
        offers: dict[str, Offer],
        current: dict[str, JsonValue] | None,
        s: DbSession,
    ) -> list[Gap]:
        """Keeps a suggested code only when the country pack accepts it and its 4-digit heading
        is in our nomenclature. Where we hold the national lines of its HS-6 subheading, it must
        also be one of them in force today; elsewhere the lines only give the display. The best
        kept code is offered with its confidence capped; the others are named in the
        reasoning. The person's `hs_code` was checked before the call (`_hs_run`)."""
        run = loaded.hs
        if run is None or checks.is_filled(current, "hs_code"):
            return []
        if run.state in ("no_text", "disabled"):
            return [Gap("hs_code", "not_stated")]
        if run.state == "bad_country":
            return [Gap("hs_code", "invalid_value")]
        if run.state == "unavailable":
            return [Gap("hs_code", "hs_suggest_unavailable")]
        pack = get_pack(run.country)
        passed: list[tuple[str, HsSuggestion, Evidence | None]] = []
        for suggestion, quote in run.suggestions:
            code = normalize_hs_code(suggestion.code)
            result = pack.validate_tariff_code(code, TradeDirection.EXPORT)
            if result.ok and all(code != c for c, _, _ in passed):
                passed.append((code, suggestion, quote))
        codes = [c for c, _, _ in passed]
        headings, lines = await self._hs_reference(s, run.country, codes)
        refused = await self._hs_refused(s, run.country, codes)
        kept = [(c, sug, q) for c, sug, q in passed if c[:4] in headings and c not in refused]
        evidence = [
            *([kept[0][2]] if kept and kept[0][2] is not None else []),
            *(
                e
                for p in _HS_TEXT_PATHS
                if p in run.fact_paths and p in offers
                for e in offers[p].evidence
            ),
        ]
        if not kept:
            return [Gap("hs_code", "no_valid_hs_code")]
        if not evidence:  # pragma: no cover - a text path is always kept to get here
            return [Gap("hs_code", "not_stated")]
        code, best, _ = kept[0]
        # A scan read by the vision model is unverified: the same cap as its other fields.
        cap = (checks.VISION_CONFIDENCE_CAP,) if run.vision else ()
        reasoning = best.reason
        if len(kept) > 1:
            also = ", ".join(format_hs_code(c) for c, _, _ in kept[1:])
            reasoning = f"{reasoning} {copy.AI_DRAFTS['hs_also_possible'].format(codes=also)}"
        description = lines.get(code) or headings[code[:4]]
        offers["hs_code"] = Offer(
            "hs_code",
            code,
            round(min(best.confidence, HS_MAX_CONFIDENCE, *cap), 4),
            evidence,
            reasoning=reasoning,
            display=f"{format_hs_code(code)} \u2014 {description}",
        )
        if not checks.is_filled(current, "hs_country"):
            offers["hs_country"] = self._record_offer(
                "hs_country",
                run.country,
                "tenant",
                self._ctx.tenant_id,
                copy.AI_DRAFTS["source_workspace_country"].format(country=run.country),
                run.country,
            )
        return []

    # ------------------------------------------------------------ response

    @staticmethod
    def _missing(
        spec: KindSpec,
        gaps: Sequence[Gap],
        kept: Sequence[Offer],
        current: dict[str, JsonValue] | None,
    ) -> list[DraftMissingRead]:
        offered = {o.path for o in kept}
        seen: set[str] = set()
        out: list[DraftMissingRead] = []
        for g in gaps:
            path = spec.form_path(g.path)
            if path in offered or path in seen or checks.is_filled(current, path):
                continue
            seen.add(path)
            out.append(DraftMissingRead(path=path, label=spec.form_label(path), reason=g.reason))
        return out

    @staticmethod
    def _field(spec: KindSpec, o: Offer) -> DraftFieldRead:
        return DraftFieldRead(
            path=o.path,
            label=spec.form_label(o.path),
            value=o.value,
            display=o.display,
            confidence=o.confidence,
            from_source=o.from_source,
            evidence=[
                DraftEvidenceRead(
                    kind=e.kind,
                    message_id=uuid.UUID(e.message_id) if e.message_id else None,
                    document_id=uuid.UUID(e.document_id) if e.document_id else None,
                    record_type=e.record_type,
                    record_id=uuid.UUID(e.record_id) if e.record_id else None,
                    page=e.page,
                    bbox=e.bbox,
                    quote=e.quote,
                    source_label=e.source_label,
                    verified=e.verified,
                )
                for e in o.evidence
            ],
            reasoning=o.reasoning,
        )

    # ------------------------------------------------------------ outcome

    async def outcome(self, draft_id: uuid.UUID, data: AIDraftOutcome) -> None:
        async with tenant_session(self._ctx, self._sessions) as s:
            row = await AIDraftRepository(s).mine(draft_id, self._user_id)
            if row is None:
                raise NotFoundError(
                    copy.AI_DRAFTS["not_found"],
                    details={"code": "ai_draft_not_found"},
                    context={"draft_id": str(draft_id)},
                )
            # --- #879: only a kind the caller may still draft (a role may change after drafting).
            stored = next((k for k in KINDS.values() if k.kind.value == row.kind), None)
            if stored is None or stored.permission not in self._permissions:
                raise _kind_forbidden(stored, row.kind)
            if row.status != AIDraftStatus.OFFERED.value:
                raise _code(ConflictError, "already_decided", "draft_already_decided")
            kept, changed = data.kept, data.changed
            valid = (
                len(set(kept)) == len(kept)
                and len(set(changed)) == len(changed)
                and not set(kept) & set(changed)
                and len(kept) + len(changed) <= row.fields_offered
                and (data.status == "saved" or not (kept or changed))
            )
            if not valid:
                raise _code(UnprocessableError, "outcome_invalid", "draft_outcome_invalid")
            row.status = data.status
            row.fields_kept = len(kept)
            row.fields_changed = len(changed)
            row.decided_at = clock.now()
            await AIDraftRepository(s).flush()
            await EventRepository(s).append(
                self._ctx,
                type="ai_draft.decided",
                subject_type="ai_draft",
                subject_id=row.id,
                payload={
                    "kind": row.kind,
                    "status": data.status,
                    "kept": len(kept),
                    "changed": len(changed),
                },
            )
