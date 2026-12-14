"""Document drafting ("Document drafting", BUILD_PROMPT §8.5; ADRs 0052, 0053).

`generate` runs one short, explicit workflow:

1. load a master-data snapshot (never message text) and pick the template (tenant or built-in);
2. optionally (off by default) ask the AI assist for a template variant and an LC 45A quote,
   accepted only if the quote is found verbatim in 45A;
3. allocate the document number (a new version keeps its number; a PI prints the order's PI number);
4. render Jinja2 in a sandbox, check every shared field against master data byte for byte, convert
   to PDF;
5. store the file through `DocumentService` (source=generated, versioned);
6. run the document check on the shipment's field matrix (`CheckService.run`), or the pure engine
   for a sales-order document;
7. propose "finalize document" through `ApprovalService.propose`. A blocking discrepancy flags the
   approval and the approval guard refuses it until the discrepancy is fixed or accepted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date

from app.ai.readers.compose_assist import ComposeAssistReader, assist_input, verified_quote
from app.clients.pdf.base import PdfRenderer, PdfRenderError, RenderedFile
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.approval_constants import ActionType, ApprovalStatus, AutomationKey
from app.core.compose_constants import (
    AGREEMENT_TYPES,
    COST_DOC_TYPES,
    OFFICE_EXPORT_TYPES,
    ComposeDocType,
    ExportFormat,
    GeneratedStatus,
)
from app.core.constants import AuditAction
from app.core.document_constants import DocumentStatus
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
    UpstreamUnavailableError,
)
from app.core.logging import get_logger
from app.core.rules_constants import CheckRunTrigger, Severity
from app.core.tenancy import TenantContext
from app.models.compose import DocumentTemplate, GeneratedDocument
from app.repositories.compose import ComposeRepositories
from app.repositories.template_buyer_variant import TemplateBuyerVariantRepository  # --- #311
from app.rules.checks.engine import run_checks
from app.rules.checks.model import CheckInput, FieldData, Finding
from app.schemas.approval import ProposalCreate, Reasoning
from app.schemas.check import CheckRunRequest
from app.schemas.compose import (
    FindingSummary,
    GeneratedDocumentMeta,
    GeneratedDocumentPage,
    GeneratedDocumentRead,
    GeneratedExport,
    GenerateRequest,
    finding_summaries,
)
from app.schemas.document import GeneratedFile
from app.services.approval_service import ApprovalService
from app.services.brand_images import load_image
from app.services.check_service import CheckService
from app.services.compose import exports
from app.services.compose import labels as catalog
from app.services.compose.agreement import check_agreement, extract_fields, first_values
from app.services.compose.context import (
    BuyerVariantRef,
    ComposeContext,
    VgmSnap,
    build_view,
    shared_fields,
)
from app.services.compose.finalize import blocking_rules, doc_name
from app.services.compose.layout import UNAVAILABLE_NOTE, WORDING_SLOTS, LayoutOptions  # --- #311
from app.services.compose.loader import Loaded, SnapshotLoader, loaded_entity
from app.services.compose.matrix import (
    Source,
    booking_values,
    build_matrix,
    document_values,
    master_values,
    stored_field_value,
)
from app.services.compose.rendering import (
    BuiltinTemplate,
    TemplateRenderError,
    builtin,
    render,
)
from app.services.document_service import DocumentService
from app.services.numbering_service import NumberingService
from app.services.shipments.coordinator import ShipmentCoordinator
from app.services.shipments.proposals import RiskSignalsUpdated

log = get_logger("compose")

SUBJECT = "generated_document"
WORKFLOW = "compose"
BLOCKING_FLAG = "blocking_discrepancy"
SERIES: dict[ComposeDocType, str] = {
    ComposeDocType.CI: "invoice",
    ComposeDocType.PL: "packing_list",
    ComposeDocType.SI: "shipping_instructions",
    ComposeDocType.VGM: "vgm_declaration",
    ComposeDocType.COO: "coo_application",
    ComposeDocType.DGD: "dg_declaration",
    ComposeDocType.INS: "insurance_declaration",
    ComposeDocType.LC_COVER: "lc_presentation",
    ComposeDocType.DRAFT: "bill_of_exchange",
    ComposeDocType.BC: "beneficiary_certificate",
    ComposeDocType.SHIPPING_ADVICE: "shipment_advice",
    # The terms sheet prints its own number, allocated when the sheet is prepared (ADR 0137).
    ComposeDocType.LC_TERMS: "lc_terms_sheet",
    ComposeDocType.COA: "certificate_of_analysis",
    ComposeDocType.CLP: "container_load_plan",  # --- #274
    ComposeDocType.LABELS: "package_labels",  # --- #324
    # --- #646 customs invoice and SLI
    ComposeDocType.CUSTOMS_INV: "customs_invoice",
    ComposeDocType.SLI: "shipper_letter_of_instruction",
    # --- end #646
    # --- #678 shipper declarations
    ComposeDocType.NON_HAZ: "non_hazardous_declaration",
    ComposeDocType.NWPD: "wood_packaging_declaration",
    # --- end #678 shipper declarations
    ComposeDocType.EVD: "export_value_declaration",  # --- #679
    ComposeDocType.REALISATION_REQUEST: "realisation_request_letter",  # --- #291
    # --- #680
    ComposeDocType.CB_AUTH: "customs_broker_authority",
    ComposeDocType.AD_LETTER: "ad_bank_letter",
    # --- end #680
}
# Documents whose goods description must correspond with LC field 45A (UCP 600 art. 18(c)).
LC_DESCRIPTION_TYPES = frozenset(
    {ComposeDocType.CI, ComposeDocType.SI, ComposeDocType.INS, ComposeDocType.COO}
)
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ComposeSettings:
    ai_assist_enabled: bool = False
    logo_max_bytes: int = 512 * 1024
    # Supplier purchase orders print what we pay: only roles that may see costs (ADR 0025).
    costs_visible: bool = True


def quotation_number(ref: str, revision: int) -> str:
    """A quotation document's number: the quotation's, with the revision after the first."""
    return ref if revision <= 1 else f"{ref}-R{revision}"


@dataclass(frozen=True)
class ResolvedTemplate:
    source: str
    ref: str
    variant: str
    locale: str
    template_id: uuid.UUID | None
    letterhead_lines: tuple[str, ...]
    logo_document_id: uuid.UUID | None


@dataclass(frozen=True)
class ContainerScope:
    """Draft a document for one container of the shipment (a VGM declaration, ADR 0091): it
    prints that container's declaration and keeps the container's number and lineage."""

    container_id: uuid.UUID
    vgm: VgmSnap
    # The container's current document of this type (a new version of it), or None.
    previous_document_id: uuid.UUID | None = None
    doc_number: str | None = None


@dataclass(frozen=True)
class AssistOutcome:
    variant: str | None = None
    goods_description: str | None = None
    explanation: str | None = None
    ai_run_id: uuid.UUID | None = None


def context_sha256(ctx: ComposeContext) -> str:
    raw = json.dumps(ctx.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def safe_name(doc_type: ComposeDocType, number: str, extension: str) -> str:
    stem = _UNSAFE_FILENAME.sub("-", number).strip("-") or "document"
    return f"{doc_type.value}-{stem}{extension}"[:200]


def _builtin_resolved(
    t: BuiltinTemplate, language: str = catalog.DEFAULT_LANGUAGE
) -> ResolvedTemplate:
    """A built-in template printing in `language` (its labels, ADR 0124)."""
    return ResolvedTemplate(
        source=t.source,
        ref=t.ref,
        variant=t.variant,
        locale=language,
        template_id=None,
        letterhead_lines=(),
        logo_document_id=None,
    )


def _tenant_resolved(t: DocumentTemplate) -> ResolvedTemplate:
    return ResolvedTemplate(
        source=t.source,
        ref=f"tenant:{t.id}@{t.version}",
        variant=t.variant,
        locale=t.locale,
        template_id=t.id,
        letterhead_lines=tuple(t.letterhead_lines),
        logo_document_id=t.logo_document_id,
    )


def _summaries(findings: list[Finding], doc_type: str) -> list[dict[str, object]]:
    return [
        FindingSummary(
            rule_key=f.rule_key,
            rule_name=f.rule_name,
            field_key=f.field_key,
            severity=f.severity,
            subject_source=f.subject_source,
            explanation=f.explanation,
            suggested_fix=f.suggested_fix,
        ).model_dump(mode="json")
        for f in findings
        if f.subject_source is not None and f.subject_source.split("#", 1)[0] == doc_type
    ]


class ComposeService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: ComposeRepositories,
        *,
        documents: DocumentService,
        checks: CheckService,
        approvals: ApprovalService,
        numbering: NumberingService,
        pdf: PdfRenderer,
        storage: ObjectStorage,
        assist: ComposeAssistReader | None = None,
        settings: ComposeSettings | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._documents = documents
        self._checks = checks
        self._approvals = approvals
        self._numbering = numbering
        self._pdf = pdf
        self._storage = storage
        self._assist = assist
        self._settings = settings or ComposeSettings()

    # ================================================================ generate

    def _ensure_options(self, req: GenerateRequest) -> None:
        """--- #324 Label options belong to LABELS alone."""
        if req.options is not None and req.type is not ComposeDocType.LABELS:
            raise UnprocessableError(
                copy.LABEL_SHEETS["options_not_supported"],
                details={"code": "options_not_supported"},
            )

    def _ensure_cost_access(self, doc_type: ComposeDocType | str) -> None:
        if doc_type in COST_DOC_TYPES and not self._settings.costs_visible:
            raise PermissionDeniedError(copy.COMPOSE["costs_hidden"])

    async def generate(
        self, req: GenerateRequest, *, container: ContainerScope | None = None
    ) -> GeneratedDocumentRead:
        doc_type = req.type
        self._ensure_cost_access(doc_type)
        self._ensure_options(req)  # --- #324
        _ensure_purpose(req)  # --- #680
        explicit = await self._explicit_template(req.template_id, doc_type, req.language)
        loaded = await self._load(req, explicit)
        applied = await self._buyer_variant(req, doc_type, loaded, explicit)  # --- #311
        if applied.explicit is not explicit:
            explicit = applied.explicit
            loaded = await self._load(req, explicit)
        loaded = await self._scoped(doc_type, loaded, container)
        assist = await self._run_assist(req, loaded) if req.ai_assist else AssistOutcome()
        template = explicit or await self._pick_template(
            doc_type, loaded, assist.variant, applied.language
        )
        if explicit is None and (
            template.letterhead_lines or template.locale != catalog.DEFAULT_LANGUAGE
        ):
            loaded = await self._load(req, template)
            loaded = await self._scoped(doc_type, loaded, container)
        shipment = loaded.shipment
        if loaded.inspection is not None:
            # One drafting at a time per inspection: its certificate keeps one lineage and number.
            await self._r.documents.documents.lock_key(
                f"{self._ctx.tenant_id}:inspection-coa:{loaded.inspection.id}"
            )
        realisation_request = loaded.realisation_request  # --- #291
        if realisation_request is not None:
            # One drafting at a time per request: its letter keeps one lineage and number.
            await self._r.documents.documents.lock_key(
                f"{self._ctx.tenant_id}:rrq-letter:{realisation_request.id}"
            )
        form = loaded.master.pack_form  # --- #680
        if shipment is not None and form is not None and form.purpose is not None:
            # One drafting at a time per (shipment, type, purpose): one lineage and number each.
            await self._r.documents.documents.lock_key(
                f"{self._ctx.tenant_id}:pack-letter:{shipment.id}:{doc_type.value}:{form.purpose}"
            )
        if container is not None:
            number = container.doc_number or await self._numbering.next(
                SERIES[doc_type], entity_id=loaded_entity(loaded)
            )
        else:
            number = await self._number(doc_type, loaded)
        lc = loaded.master.lc
        goods = None
        if doc_type in LC_DESCRIPTION_TYPES and lc is not None and lc.goods_description:
            goods = assist.goods_description or lc.goods_description
        ctx = ComposeContext(
            doc_type=doc_type,
            doc_number=number,
            doc_date=req.doc_date or clock.now().date(),
            master=loaded.master,
            goods_description=goods,
            **applied.context_fields(template.locale),  # --- #311
        )
        html = await self._render(template, ctx)

        rendered = await self._to_file(html)
        inspection = loaded.inspection
        # A certificate of analysis is its inspection's own lineage; its file sits on the
        # inspection's shipment so a required CoA counts once it is finalised (ADR 0135).
        doc_shipment_id = shipment.id if shipment else None
        lineage_document_id = container.previous_document_id if container else None
        if inspection is not None:
            doc_shipment_id = inspection.shipment_id
            previous = await self._r.quality.inspections.coa_documents([inspection.id])
            lineage_document_id = (
                previous[inspection.id].document_id if inspection.id in previous else None
            )
        if (
            realisation_request is not None
        ):  # --- #291 the letter's own lineage, kept on the request
            lineage_document_id = realisation_request.letter_document_id
        purposed = await self._purpose_previous(doc_type, loaded)  # --- #680 per-purpose lineage
        if purposed is not None:
            lineage_document_id = purposed[0]
        stored = await self._documents.store_generated(
            GeneratedFile(
                document_type_code=doc_type.value,
                data=rendered.data,
                mime_type=rendered.mime_type,
                filename=safe_name(doc_type, number, rendered.extension),
                doc_number=number,
                shipment_id=doc_shipment_id,
                sales_order_id=loaded.sales_order.id if loaded.sales_order else None,
                own_lineage=container is not None
                or inspection is not None
                or realisation_request is not None  # --- #291
                or (form is not None and form.purpose is not None),  # --- #680 own per purpose
                lineage_document_id=lineage_document_id,
                quotation_id=loaded.quotation.id if loaded.quotation else None,
                purchase_order_id=loaded.purchase_order.id if loaded.purchase_order else None,
            )
        )
        document = stored.document
        if not stored.created:
            existing = await self._r.generated.by_document(document.id)
            if existing is not None:
                # --- #233 si draft
                await _record_si_drafted(self._r, self._ctx, loaded, document.id, existing)
                # --- #220 dg declaration
                await _record_dgd_generated(self._r, self._ctx, loaded, document.id, existing)
                return await self._read(existing)

        await self._supersede(document.lineage_id, keep=document.id)
        printed = first_values(extract_fields(html))
        gen = await self._r.generated.add(
            GeneratedDocument(
                tenant_id=self._ctx.tenant_id,
                document_id=document.id,
                lineage_id=document.lineage_id,
                document_type_code=doc_type.value,
                shipment_id=shipment.id if shipment else None,
                sales_order_id=loaded.sales_order.id if loaded.sales_order else None,
                quotation_id=loaded.quotation.id if loaded.quotation else None,
                purchase_order_id=loaded.purchase_order.id if loaded.purchase_order else None,
                inspection_id=inspection.id if inspection is not None else None,
                realisation_request_id=(  # --- #291
                    realisation_request.id if realisation_request is not None else None
                ),
                doc_number=number,
                doc_date=ctx.doc_date,
                status=GeneratedStatus.PROPOSED.value,
                template_id=template.template_id,
                template_ref=template.ref,
                variant=template.variant,
                locale=template.locale,
                context=ctx.model_dump(mode="json"),
                context_sha256=context_sha256(ctx),
                html=html,
                fields=printed,
                blocking_count=0,
                findings=[],
                ai_run_id=assist.ai_run_id,
                ai_explanation=assist.explanation,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        # --- #233 si draft
        await _record_si_drafted(self._r, self._ctx, loaded, document.id, gen)
        # --- #220 dg declaration
        await _record_dgd_generated(self._r, self._ctx, loaded, document.id, gen)
        await self._check(gen, ctx, printed)
        await self._propose(gen)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=gen.id,
            summary=copy.COMPOSE["stored"].format(
                name=f"{doc_name(gen.document_type_code)} {number}", version=document.version
            )[:500],
        )
        await self._r.events.append(
            self._ctx,
            type="document.drafted",
            subject_type="document",
            subject_id=gen.document_id,
            payload={
                "generated_document_id": str(gen.id),
                "document_type_code": gen.document_type_code,
                "doc_number": number,
                "status": gen.status,
                "blocking": gen.blocking_count,
                "shipment_id": str(gen.shipment_id) if gen.shipment_id else None,
                "sales_order_id": str(gen.sales_order_id) if gen.sales_order_id else None,
                "quotation_id": str(gen.quotation_id) if gen.quotation_id else None,
                "purchase_order_id": str(gen.purchase_order_id) if gen.purchase_order_id else None,
                "inspection_id": str(gen.inspection_id) if gen.inspection_id else None,
                "realisation_request_id": (  # --- #291
                    str(gen.realisation_request_id) if gen.realisation_request_id else None
                ),
            },
        )
        return await self._read(gen)

    async def _scoped(
        self, doc_type: ComposeDocType, loaded: Loaded, container: ContainerScope | None
    ) -> Loaded:
        """One container's document (VGM per container, ADR 0091). A shipment-wide VGM is refused
        once VGM is declared per container, so the two never share a lineage."""
        shipment = loaded.shipment
        if container is None:
            per_container = (
                doc_type is ComposeDocType.VGM
                and shipment is not None
                and await self._r.shipments.vgm.any_for_shipment(shipment.id)
            )
            if per_container:
                raise ConflictError(
                    copy.EXECUTION["vgm_per_container"], details={"code": "vgm_per_container"}
                )
            return loaded
        if not any(c.id == container.container_id for c in loaded.master.containers):
            raise NotFoundError(copy.SHIPMENT["container_not_found"])
        # The snapshot keeps every container (master data for the document check); the
        # document prints the one container from `vgm`.
        master = loaded.master.model_copy(update={"vgm": container.vgm})
        return replace(loaded, master=master)

    async def preview(self, req: GenerateRequest) -> str:
        """The HTML exactly as `generate` would render it, with nothing stored, numbered or
        proposed (the number shows as a placeholder unless the document already has one)."""
        doc_type = req.type
        self._ensure_cost_access(doc_type)
        self._ensure_options(req)  # --- #324
        _ensure_purpose(req)  # --- #680
        explicit = await self._explicit_template(req.template_id, doc_type, req.language)
        loaded = await self._load(req, explicit)
        applied = await self._buyer_variant(req, doc_type, loaded, explicit)  # --- #311
        if applied.explicit is not explicit:
            explicit = applied.explicit
            loaded = await self._load(req, explicit)
        template = explicit or await self._pick_template(doc_type, loaded, None, applied.language)
        if explicit is None and (
            template.letterhead_lines or template.locale != catalog.DEFAULT_LANGUAGE
        ):
            loaded = await self._load(req, template)
        number = await self._existing_number(doc_type, loaded) or "DRAFT"
        lc = loaded.master.lc
        goods = (
            lc.goods_description
            if doc_type in LC_DESCRIPTION_TYPES and lc is not None and lc.goods_description
            else None
        )
        ctx = ComposeContext(
            doc_type=doc_type,
            doc_number=number,
            doc_date=req.doc_date or clock.now().date(),
            master=loaded.master,
            goods_description=goods,
            **applied.context_fields(template.locale),  # --- #311
        )
        return await self._render(template, ctx)

    # ================================================================ reads

    async def get(self, generated_id: uuid.UUID) -> GeneratedDocumentRead:
        return await self._read(await self._require(generated_id))

    async def preview_pdf(self, req: GenerateRequest) -> bytes:
        """Use the same access checks and rendering as HTML preview without issuing a document."""
        rendered = await self._to_file(await self.preview(req))
        if not rendered.is_pdf:
            raise UpstreamUnavailableError(copy.COMPOSE["pdf_failed"])
        return rendered.data

    async def html(self, generated_id: uuid.UUID) -> str:
        return (await self._require(generated_id)).html

    async def search(
        self,
        *,
        shipment_id: uuid.UUID | None = None,
        sales_order_id: uuid.UUID | None = None,
        document_type_code: ComposeDocType | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        quotation_id: uuid.UUID | None = None,
        purchase_order_id: uuid.UUID | None = None,
        inspection_id: uuid.UUID | None = None,
        out_of_date: bool | None = None,  # --- #649
    ) -> GeneratedDocumentPage:
        if document_type_code is not None:
            self._ensure_cost_access(document_type_code)
        rows, next_cursor = await self._r.generated.search(
            shipment_id=shipment_id,
            sales_order_id=sales_order_id,
            document_type_code=document_type_code.value if document_type_code else None,
            cursor=cursor,
            limit=limit,
            quotation_id=quotation_id,
            purchase_order_id=purchase_order_id,
            inspection_id=inspection_id,
            out_of_date=out_of_date,  # --- #649
            exclude_types=(
                () if self._settings.costs_visible else tuple(t.value for t in COST_DOC_TYPES)
            ),
        )
        return GeneratedDocumentPage(
            items=[await self._read(r) for r in rows], next_cursor=next_cursor
        )

    async def export(self, generated_id: uuid.UUID, fmt: ExportFormat) -> GeneratedExport:
        gen = await self._require(generated_id)
        doc_type = ComposeDocType(gen.document_type_code)
        if doc_type not in OFFICE_EXPORT_TYPES:
            raise ConflictError(copy.COMPOSE["no_export"].format(format=fmt.value.upper()))
        ctx = ComposeContext.model_validate(gen.context)
        if fmt is ExportFormat.DOCX:
            data, media = exports.to_docx(ctx, gen.locale), exports.DOCX_MIME
        else:
            data, media = exports.to_xlsx(ctx, gen.locale), exports.XLSX_MIME
        return GeneratedExport(
            format=fmt,
            filename=safe_name(doc_type, gen.doc_number, f".{fmt.value}"),
            media_type=media,
            data=data,
        )

    # ================================================================ steps

    async def _load(self, req: GenerateRequest, template: ResolvedTemplate | None) -> Loaded:
        """The snapshot for the request, with the template's letterhead and language."""
        return await SnapshotLoader(self._r, self._ctx.tenant_id).for_request(
            req.type,
            shipment_id=req.shipment_id,
            sales_order_id=req.sales_order_id,
            letterhead_lines=template.letterhead_lines if template else (),
            quotation_id=req.quotation_id,
            purchase_order_id=req.purchase_order_id,
            inspection_id=req.inspection_id,
            language=template.locale if template else catalog.DEFAULT_LANGUAGE,
            options=req.options,  # --- #324
            realisation_request_id=req.realisation_request_id,  # --- #291
            purpose=req.purpose,  # --- #680
        )

    # --- #311 buyer variant (ADR 0358)
    async def _buyer_variant(
        self,
        req: GenerateRequest,
        doc_type: ComposeDocType,
        loaded: Loaded,
        explicit: ResolvedTemplate | None,
    ) -> AppliedVariant:
        """The buyer's live variant for this document type, applied after an explicit template or
        language of the request (a person's choice wins) and before the buyer's language hint."""
        language = req.language
        buyer_id = await self._variant_buyer_id(loaded)
        variant = (
            await TemplateBuyerVariantRepository(self._r.generated.db).find_live(
                doc_type.value, buyer_id
            )
            if buyer_id is not None
            else None
        )
        if variant is None:
            return AppliedVariant(explicit=explicit, language=language)
        known = LayoutOptions.model_fields
        layout = LayoutOptions(**{k: bool(v) for k, v in variant.options.items() if k in known})
        if not self._settings.costs_visible:
            # The cost-visibility rule wins over the buyer's switch (AC4).
            layout = layout.model_copy(update={"show_unit_prices": False})
        wording = {
            slot: text
            for slot in WORDING_SLOTS
            if isinstance(raw := variant.wording.get(slot), str) and (text := raw.strip())
        }
        if req.template_id is None and req.language is None:
            if variant.template_id is not None:
                try:
                    explicit = await self._explicit_template(variant.template_id, doc_type)
                except (NotFoundError, ConflictError, UnprocessableError):
                    explicit = None  # the template was archived or switched off: use the locale
            if explicit is None:
                found = catalog.supported(variant.locale)
                if found is not None and found in catalog.offered_languages(doc_type):
                    language = variant.locale
        return AppliedVariant(
            explicit=explicit,
            language=language,
            layout=layout,
            wording=wording,
            variant_id=variant.id,
            variant_version=variant.version,
        )

    async def _variant_buyer_id(self, loaded: Loaded) -> uuid.UUID | None:
        """The shipment's or order's customer, else the consignee; never an archived party."""
        buyer = loaded.buyer
        if buyer is not None:
            return buyer.id if buyer.archived_at is None else None
        if loaded.shipment is None or loaded.shipment.consignee_id is None:
            return None
        consignee = await self._r.shipments.parties.get_live(loaded.shipment.consignee_id)
        return consignee.id if consignee is not None else None

    async def _explicit_template(
        self, template_id: uuid.UUID | None, doc_type: ComposeDocType, language: str | None = None
    ) -> ResolvedTemplate | None:
        if template_id is None:
            return None
        row = await self._r.templates.get_live(template_id)
        if row is None:
            raise NotFoundError(copy.COMPOSE["template_not_found"])
        if row.document_type_code != doc_type.value:
            raise UnprocessableError(
                copy.COMPOSE["template_wrong_type"].format(
                    template_type=doc_name(row.document_type_code), doc_type=doc_name(doc_type)
                )
            )
        if not row.is_active:
            raise ConflictError(copy.COMPOSE["template_inactive"])
        if language is not None and language != row.locale:
            raise UnprocessableError(
                copy.COMPOSE["template_language"].format(
                    template_language=row.locale, language=language
                ),
                details={"code": "template_language", "template_language": row.locale},
            )
        return _tenant_resolved(row)

    async def _pick_template(
        self,
        doc_type: ComposeDocType,
        loaded: Loaded,
        variant: str | None,
        language: str | None = None,
    ) -> ResolvedTemplate:
        """A requested language: the workspace's template in it, else the built-in with its
        labels (422 when there is neither). Otherwise the buyer's language, then the workspace's,
        decides: the workspace's templates first (that language's, then its default), else the
        built-in in the first of those languages it has labels for, else English (ADR 0124)."""
        if language is not None:
            rows = [
                c
                for c in await self._r.templates.candidates(doc_type.value, language)
                if c.locale == language
            ]
            if variant:
                rows = [c for c in rows if c.variant == variant] or rows
            if rows:
                return _tenant_resolved(rows[0])
            found = catalog.supported(language)
            offered = catalog.offered_languages(doc_type)
            if found is None or found not in offered:
                raise UnprocessableError(
                    copy.COMPOSE["language_unavailable"].format(
                        language=language,
                        available=", ".join(offered),
                    ),
                    details={
                        "code": "language_unavailable",
                        "available": list(offered),
                    },
                )
            return _builtin_resolved(builtin(doc_type), found)
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        workspace = (tenant.locale if tenant else None) or catalog.DEFAULT_LANGUAGE
        hint = loaded.locale_hint or workspace
        locale = hint[:2].lower()
        candidates = await self._r.templates.candidates(doc_type.value, locale)
        if variant:
            chosen = [c for c in candidates if c.variant == variant]
            if chosen:
                return _tenant_resolved(chosen[0])
        if candidates:
            return _tenant_resolved(candidates[0])
        found = (
            catalog.automatic_language(hint)
            or catalog.automatic_language(workspace)
            or catalog.DEFAULT_LANGUAGE
        )
        return _builtin_resolved(builtin(doc_type), found)

    async def _variants(self, doc_type: ComposeDocType) -> list[str]:
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        rows = await self._r.templates.candidates(doc_type.value, tenant.locale if tenant else "en")
        return sorted({"standard", *(r.variant for r in rows)})

    async def _run_assist(self, req: GenerateRequest, loaded: Loaded) -> AssistOutcome:
        """Optional and off by default. Model output is used only after deterministic checks."""
        if not self._settings.ai_assist_enabled or self._assist is None:
            return AssistOutcome()
        lc = loaded.master.lc
        variants = await self._variants(req.type)
        result = await self._assist.read(
            self._ctx,
            assist_input(
                doc_type=req.type.value,
                variants=variants,
                lc_goods_description=lc.goods_description if lc else None,
                order_lines=[line.description for line in loaded.master.lines],
                lc_ref=f"lc:{lc.lc_number}" if lc else None,
            ),
            workflow=WORKFLOW,
            node="assist",
            shipment_id=loaded.shipment.id if loaded.shipment else None,
        )
        if not result.ok or result.output is None:
            return AssistOutcome(
                explanation=copy.COMPOSE["ai_unavailable"], ai_run_id=result.run.id
            )
        out = result.output
        quote = verified_quote(out.goods_description_quote, lc.goods_description if lc else None)
        notes = [out.explanation]
        if out.goods_description_quote and quote is None:
            notes.append(copy.COMPOSE["ai_quote_rejected"])
        elif quote is not None:
            notes.append(copy.COMPOSE["ai_quote_used"])
        notes.extend(out.conflicts)
        return AssistOutcome(
            variant=out.variant if out.variant in variants else None,
            goods_description=quote,
            explanation=" ".join(n for n in notes if n)[:2000],
            ai_run_id=result.run.id,
        )

    async def _existing_number(self, doc_type: ComposeDocType, loaded: Loaded) -> str | None:
        if doc_type is ComposeDocType.PI:
            return loaded.master.pi_number
        if doc_type is ComposeDocType.QUOTATION and loaded.quotation is not None:
            return quotation_number(loaded.quotation.ref, loaded.quotation.revision)
        if doc_type is ComposeDocType.SUPPLIER_PO and loaded.purchase_order is not None:
            return loaded.purchase_order.ref
        if doc_type is ComposeDocType.LC_TERMS and loaded.master.lc_terms is not None:
            return loaded.master.lc_terms.ref
        if loaded.inspection is not None:
            # A new version of an inspection's certificate keeps its number.
            previous = await self._r.quality.inspections.coa_documents([loaded.inspection.id])
            gen = previous.get(loaded.inspection.id)
            return gen.doc_number if gen is not None else None
        if (
            loaded.realisation_request is not None
        ):  # --- #291 a new version keeps the letter's number
            letter = loaded.realisation_request.letter_document_id
            gen = await self._r.generated.by_document(letter) if letter is not None else None
            return gen.doc_number if gen is not None else None
        if loaded.shipment is None:
            return None
        form = loaded.master.pack_form  # --- #680 a purposed letter: only its own purpose's number
        if form is not None and form.purpose is not None:
            purposed = await self._purpose_previous(doc_type, loaded)
            return purposed[1] if purposed is not None else None
        current = await self._r.documents.documents.current_for_subject(
            subject="shipment", subject_id=loaded.shipment.id, type_code=doc_type.value
        )
        if current is not None and current.source == "generated" and current.doc_number:
            return current.doc_number
        if doc_type is ComposeDocType.CI:
            # Invoiced first, drawn up after: the document prints the invoice's number.
            return await self._r.lookups.invoice_ref(loaded.shipment.id)
        return None

    # --- #680 one lineage per (type, purpose) of a pack letter (ADR 0710)
    async def _purpose_previous(
        self, doc_type: ComposeDocType, loaded: Loaded
    ) -> tuple[uuid.UUID, str] | None:
        """For a pack letter drafted for a purpose (AD_LETTER), the document and number of the
        shipment's latest letter of the same purpose: a new version continues that lineage and
        keeps its number. None for another purpose's first letter and for every other document."""
        form = loaded.master.pack_form
        if loaded.shipment is None or form is None or form.purpose is None:
            return None
        previous = await self._r.generated.latest_with_purpose(
            loaded.shipment.id, doc_type.value, form.purpose
        )
        return (previous.document_id, previous.doc_number) if previous is not None else None

    # --- end #680

    async def _number(self, doc_type: ComposeDocType, loaded: Loaded) -> str:
        """A new version keeps the document's number; a PI prints the order's PI number."""
        existing = await self._existing_number(doc_type, loaded)
        if existing:
            return existing
        # Numbered in the series of the record's legal entity (ADR 0130 §4).
        return await self._numbering.next(SERIES[doc_type], entity_id=loaded_entity(loaded))

    async def _logo(self, document_id: uuid.UUID | None) -> str | None:
        if document_id is None:
            return None
        doc = await self._r.documents.documents.get_doc(document_id)
        if (
            doc is None
            or doc.mime_type not in ("image/png", "image/jpeg")
            or doc.size_bytes > self._settings.logo_max_bytes
        ):
            return None
        data = await self._storage.get(self._ctx, doc.storage_key)
        return f"data:{doc.mime_type};base64,{base64.b64encode(data).decode()}"

    async def _brand_uri(self, key: str | None) -> str | None:
        """A workspace brand or signature image (ADR 0078) as a data URI, or None."""
        loaded = await load_image(self._ctx, self._storage, key)
        if loaded is None:
            return None
        data, info = loaded
        return f"data:{info.mime_type};base64,{base64.b64encode(data).decode()}"

    async def _render(self, template: ResolvedTemplate, ctx: ComposeContext) -> str:
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        # The template's own logo wins; else the workspace logo (SET-02).
        logo = await self._logo(template.logo_document_id)
        if logo is None and tenant is not None:
            logo = await self._brand_uri(tenant.logo_key)
        # A letterhead image replaces the logo + lines header, unless the template sets lines.
        letterhead = None
        if tenant is not None and not template.letterhead_lines:
            letterhead = await self._brand_uri(tenant.letterhead_key)
        signature = None
        signatory = ctx.master.signatory
        if signatory is not None and signatory.membership_id is not None:
            member = await self._r.memberships.get(signatory.membership_id)
            signature = await self._brand_uri(member.signature_key if member else None)
        view = build_view(
            ctx,
            logo_data_uri=logo,
            letterhead_data_uri=letterhead,
            signature_data_uri=signature,
            language=template.locale,
        )
        try:
            html = render(template.source, view, language=template.locale)
        except TemplateRenderError as exc:
            raise UnprocessableError(
                copy.COMPOSE["template_invalid"].format(reason=exc.message),
                details={"kind": exc.kind, "line": exc.line},
            ) from exc
        if ctx.doc_type in AGREEMENT_TYPES:
            problems = check_agreement(shared_fields(ctx, view), html)
            if problems:
                keys = sorted({p.key for p in problems})
                raise ConflictError(
                    copy.COMPOSE["template_disagrees"].format(keys=", ".join(keys[:10])),
                    details={"fields": keys},
                )
        return html

    async def _to_file(self, html: str) -> RenderedFile:
        try:
            return await self._pdf.render(html)
        except PdfRenderError as exc:
            log.warning("pdf_render_failed", tenant_id=str(self._ctx.tenant_id), error=str(exc))
            raise UpstreamUnavailableError(copy.COMPOSE["pdf_failed"]) from exc

    async def _supersede(self, lineage_id: uuid.UUID, *, keep: uuid.UUID) -> None:
        for row in await self._r.generated.latest_in_lineage(lineage_id):
            if row.document_id != keep and row.status in (
                GeneratedStatus.PROPOSED,
                GeneratedStatus.BLOCKED,
            ):
                row.status = GeneratedStatus.SUPERSEDED.value
                row.updated_by = self._ctx.actor_id
        await self._r.generated.flush()

    # ---------------------------------------------------------------- document check

    async def _check(
        self, gen: GeneratedDocument, ctx: ComposeContext, printed: dict[str, str]
    ) -> None:
        currency = ctx.master.currency
        this = Source(
            key=gen.document_type_code,
            values=document_values(printed, currency),
            document_id=gen.document_id,
        )
        base = [
            Source(key="MASTER", values=master_values(ctx)),
            Source(key="BOOKING", values=booking_values(ctx)),
            this,
        ]
        if gen.shipment_id is None:
            _, specs, _ = await self._checks.specs()
            findings = run_checks(
                CheckInput(fields=build_matrix(base)), specs, lc=None, as_of=gen.doc_date
            )
            relevant = _summaries(findings, gen.document_type_code)
            gen.findings = relevant
            gen.blocking_count = sum(
                1
                for f in findings
                if f.severity is Severity.BLOCKING
                and f.subject_source is not None
                and f.subject_source.split("#", 1)[0] == gen.document_type_code
            )
            await self._r.generated.flush()
            return
        sources = [*base, *await self._other_sources(gen)]
        run = await self._checks.run(
            CheckRunRequest(
                shipment_id=gen.shipment_id,
                fields=build_matrix(sources),
                documents=[s.key for s in sources if s.key not in ("MASTER", "BOOKING")],
                lc_id=await self._lc_id(gen.shipment_id) if ctx.master.lc else None,
                as_of=gen.doc_date,
                trigger=CheckRunTrigger.DOCUMENT_RECEIVED,
            )
        )
        gen.check_run_id = run.id
        gen.findings = [
            FindingSummary(
                rule_key=d.rule_key,
                rule_name=d.rule_name,
                field_key=d.field_key,
                severity=d.severity,
                subject_source=d.subject_source,
                explanation=d.explanation,
                suggested_fix=d.suggested_fix,
            ).model_dump(mode="json")
            for d in run.discrepancies
            if d.subject_source and d.subject_source.split("#", 1)[0] == gen.document_type_code
        ]
        gen.blocking_count = len(await blocking_rules(self._r, gen))
        await self._r.generated.flush()
        open_blocking = await self._r.lookups.count_open_blocking(gen.shipment_id)
        await ShipmentCoordinator(self._ctx, self._r.shipments).apply(
            gen.shipment_id, RiskSignalsUpdated(open_blocking_discrepancies=open_blocking)
        )

    async def _lc_id(self, shipment_id: uuid.UUID) -> uuid.UUID | None:
        shipment = await self._r.shipments.shipments.get_live(shipment_id)
        return shipment.lc_id if shipment else None

    async def _other_sources(self, gen: GeneratedDocument) -> list[Source]:
        """The shipment's other current documents: generated ones by what they printed, received
        ones by the fields a person (or calibrated auto-accept) vouched for."""
        assert gen.shipment_id is not None
        docs = [
            d
            for d in await self._r.lookups.current_documents(gen.shipment_id)
            if d.id != gen.document_id and d.document_type_code != "OTHER"
        ]
        counts: dict[str, int] = {gen.document_type_code: 1}
        out: list[Source] = []
        received: list[tuple[str, uuid.UUID]] = []
        for doc in docs:
            n = counts[doc.document_type_code] = counts.get(doc.document_type_code, 0) + 1
            key = doc.document_type_code if n == 1 else f"{doc.document_type_code}#{n}"
            other = await self._r.generated.by_document(doc.id)
            if other is not None:
                currency = (other.context.get("master") or {}).get("currency")
                out.append(
                    Source(
                        key=key,
                        values=document_values(other.fields, currency),
                        document_id=doc.id,
                    )
                )
            else:
                received.append((key, doc.id))
        fields = await self._r.lookups.accepted_fields([doc_id for _, doc_id in received])
        for key, doc_id in received:
            values: dict[str, FieldData] = {}
            for f in fields:
                if f.document_id != doc_id or f.row_index is not None:
                    continue
                value = stored_field_value(f.normalized, f.value_text)
                if value is not None:
                    values[f.field_key] = value
            if values:
                out.append(Source(key=key, values=values, document_id=doc_id))
        return out

    # ---------------------------------------------------------------- approval

    async def _propose(self, gen: GeneratedDocument) -> None:
        name = doc_name(gen.document_type_code)
        rules = await blocking_rules(self._r, gen)
        reasoning = (
            copy.COMPOSE["reasoning_blocked"].format(count=len(rules), rules="; ".join(rules))
            if rules
            else copy.COMPOSE["reasoning"]
        )
        if gen.ai_explanation:
            reasoning = f"{reasoning} {gen.ai_explanation}"
        outcome = await self._approvals.propose(
            ProposalCreate(
                automation=AutomationKey.DOCUMENT_DRAFTING,
                action_type=ActionType.FINALIZE_DOCUMENT,
                summary=copy.COMPOSE["summary"].format(name=name, number=gen.doc_number)[:300],
                subject_type="document",
                subject_id=gen.document_id,
                payload={
                    "document_id": str(gen.document_id),
                    "generated_document_id": str(gen.id),
                    "document_type_code": gen.document_type_code,
                    "doc_number": gen.doc_number,
                    "blocking_rules": rules,
                },
                reasoning=Reasoning(
                    trigger=copy.COMPOSE["trigger"].format(name=name, number=gen.doc_number),
                    reasoning=reasoning[:2000],
                    if_approved=copy.COMPOSE["if_approved"],
                ),
                risk_flags=[BLOCKING_FLAG] if rules else [],
                ai_run_id=gen.ai_run_id,
                dedupe_key=f"compose:finalize:{gen.document_id}",
            )
        )
        gen.approval_id = outcome.approval.id
        gen.status = (GeneratedStatus.BLOCKED if rules else GeneratedStatus.PROPOSED).value
        doc = await self._r.documents.documents.get_doc(gen.document_id, lock=True)
        if doc is not None:
            doc.status = (DocumentStatus.DISCREPANCY if rules else DocumentStatus.IN_REVIEW).value
        await self._r.generated.flush()

    # ---------------------------------------------------------------- helpers

    async def _require(self, generated_id: uuid.UUID) -> GeneratedDocument:
        row = await self._r.generated.get(generated_id)
        if row is None:
            raise NotFoundError(copy.COMPOSE["generated_not_found"])
        self._ensure_cost_access(row.document_type_code)
        if row.purchase_order_id is not None and not self._settings.costs_visible:
            raise PermissionDeniedError(copy.COMPOSE["costs_hidden"])
        return row

    # --- #681 reissue (ADR 0711)
    async def reissue_source(self, generated_id: uuid.UUID) -> GeneratedDocument:
        """The row to reissue: 404 for another tenant's or an unreadable one, as every read."""
        return await self._require(generated_id)

    async def reissue_request(
        self, row: GeneratedDocument, doc_date: date | None = None
    ) -> GenerateRequest:
        """The request that drafts `row` again: the same type and subject, its template while that
        is still live and active (else the default is picked) and its language."""
        template = await self._r.templates.get_live(row.template_id) if row.template_id else None
        template_id = template.id if template is not None and template.is_active else None
        shipment_id = row.shipment_id
        sales_order_id = None if shipment_id else row.sales_order_id
        quotation_id = None if shipment_id or sales_order_id else row.quotation_id
        purchase_order_id = (
            None if shipment_id or sales_order_id or quotation_id else row.purchase_order_id
        )
        is_coa = row.document_type_code == ComposeDocType.COA.value
        return GenerateRequest(
            type=ComposeDocType(row.document_type_code),
            shipment_id=None if is_coa else shipment_id,
            sales_order_id=None if is_coa else sales_order_id,
            quotation_id=None if is_coa else quotation_id,
            purchase_order_id=None if is_coa else purchase_order_id,
            inspection_id=row.inspection_id if is_coa else None,
            template_id=template_id,
            doc_date=doc_date,
            language=row.locale,
        )

    # --- end #681 reissue

    async def _read(self, gen: GeneratedDocument) -> GeneratedDocumentRead:
        doc = await self._r.documents.documents.get_doc(gen.document_id)
        assert doc is not None
        approval = (
            await self._r.approvals.approvals.get(gen.approval_id) if gen.approval_id else None
        )
        return GeneratedDocumentRead(
            id=gen.id,
            document_id=gen.document_id,
            lineage_id=gen.lineage_id,
            document_version=doc.version,
            document_type_code=ComposeDocType(gen.document_type_code),
            document_type_name=doc_name(gen.document_type_code),
            shipment_id=gen.shipment_id,
            sales_order_id=gen.sales_order_id,
            quotation_id=gen.quotation_id,
            purchase_order_id=gen.purchase_order_id,
            inspection_id=gen.inspection_id,
            realisation_request_id=gen.realisation_request_id,  # --- #291
            doc_number=gen.doc_number,
            doc_date=gen.doc_date,
            status=GeneratedStatus(gen.status),
            template_id=gen.template_id,
            template_ref=gen.template_ref,
            variant=gen.variant,
            locale=gen.locale,
            mime_type=doc.mime_type,
            filename=doc.original_filename,
            context_sha256=gen.context_sha256,
            check_run_id=gen.check_run_id,
            blocking_count=gen.blocking_count,
            findings=finding_summaries(list(gen.findings)),
            approval_id=gen.approval_id,
            approval_status=ApprovalStatus(approval.status) if approval else None,
            ai_run_id=gen.ai_run_id,
            ai_explanation=gen.ai_explanation,
            issued_at=gen.issued_at,
            created_at=gen.created_at,
            # --- #649 out-of-date documents
            out_of_date=gen.out_of_date,
            changed_fields=list(gen.changed_fields),
            staleness_checked_at=gen.staleness_checked_at,
            # --- end #649
            version=gen.version,  # --- #681 reissue
            meta=_meta(gen),  # --- #311
        )


# --- #233 si draft (ADR 0353)
async def _record_si_drafted(
    repos: ComposeRepositories,
    ctx: TenantContext,
    loaded: Loaded,
    document_id: uuid.UUID,
    gen: GeneratedDocument,
) -> None:
    """A shipping instructions document records which draft version it was drafted from."""
    if gen.document_type_code != ComposeDocType.SI.value or loaded.shipment is None:
        return
    from app.repositories.si_draft import SiDraftRepository
    from app.services.si_draft_service import record_drafted

    await record_drafted(
        SiDraftRepository(repos.templates.db),
        ctx,
        shipment_id=loaded.shipment.id,
        version=loaded.si_draft_version,
        document_id=document_id,
        generated_document_id=gen.id,
        doc_number=gen.doc_number,
    )


# --- end #233


# --- #220 dg declaration (ADR 0352)
async def _record_dgd_generated(
    repos: ComposeRepositories,
    ctx: TenantContext,
    loaded: Loaded,
    document_id: uuid.UUID,
    gen: GeneratedDocument,
) -> None:
    """A DGD generated from a complete declaration makes the declaration final."""
    if gen.document_type_code != ComposeDocType.DGD.value or loaded.shipment is None:
        return
    from app.services.dg_declaration_service import record_generated

    await record_generated(
        repos,
        ctx,
        shipment=loaded.shipment,
        version=loaded.dg_declaration_version,
        document_id=document_id,
        generated_document_id=gen.id,
        doc_number=gen.doc_number,
    )


# --- end #220


# --- #311 buyer variant (ADR 0358)
@dataclass(frozen=True)
class AppliedVariant:
    """What a buyer's variant changes for one document: the template and language to pick (an
    explicit request value already wins), the layout switches and the buyer's wording."""

    explicit: ResolvedTemplate | None
    language: str | None
    layout: LayoutOptions = field(default_factory=LayoutOptions)
    wording: Mapping[str, str] = field(default_factory=dict)
    variant_id: uuid.UUID | None = None
    variant_version: int | None = None

    def context_fields(self, document_language: str) -> dict[str, object]:
        if self.variant_id is None or self.variant_version is None:
            return {}
        # The same language the view prints in (a language without a catalog prints English).
        printed = catalog.supported(document_language) or catalog.DEFAULT_LANGUAGE
        unavailable = self.layout.amount_in_words and printed.split("-", 1)[0] != "en"
        return {
            "layout": self.layout,
            "buyer_wording": dict(self.wording),
            "buyer_variant": BuyerVariantRef(
                id=self.variant_id,
                version=self.variant_version,
                notes=[UNAVAILABLE_NOTE] if unavailable else [],
            ),
        }


def _meta(gen: GeneratedDocument) -> GeneratedDocumentMeta:
    ref = gen.context.get("buyer_variant")
    if not ref:
        return GeneratedDocumentMeta()
    return GeneratedDocumentMeta(
        buyer_variant_id=ref["id"],
        buyer_variant_version=ref["version"],
        notes=list(ref.get("notes", [])),
    )


# --- end #311


# --- #680 CB_AUTH and AD_LETTER (ADR 0710)
def _ensure_purpose(req: GenerateRequest) -> None:
    """A purpose belongs to pack letters only: any other type refuses it (422
    `purpose_not_supported`). Pack documents are checked by the loader, after the
    `doc_type_not_offered` guard."""
    from app.packs.compose_forms import pack_only_types
    from app.services.compose.loader import purpose_not_supported

    if req.purpose is not None and req.type.value not in pack_only_types():
        raise purpose_not_supported(req.type.value, req.purpose)


# --- end #680
