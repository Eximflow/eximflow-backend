"""LC terms sheets (ADR 0137; LC-07, LC-03c).

Before the buyer opens a letter of credit, the exporter tells them which terms it can comply with.
`create` builds them from the sales order (amount, latest shipment, partial shipments and
transhipment, goods and PI), the documents the rule packs require (never a model) and UCP 600
defaults (21-day presentation, expiry after it in our country, ±5% for goods sold by measure),
stores them as a revision with the source of every clause, and generates the terms-sheet document
through compose (proposed for finalising like every generated document). A draft can be edited
(changed clauses become the person's); `mark-sent` records that it went to the buyer (the message
itself goes through the composer).

When the LC arrives, `TermsSheetChecker` compares its terms with the sheet of the orders it
covers: every term less favourable than asked is a deviation, flagged on the matching clause of
the LC's scrutiny (and listed by `GET /letters-of-credit/{id}/terms-sheet-comparison`).
"""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from typing import Any

from app.core import clock, copy
from app.core.compose_constants import ComposeDocType, GeneratedStatus
from app.core.constants import AuditAction
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.order_constants import SalesOrderStatus
from app.core.sell_constants import LC_TERMS_SERIES, TermSource, TermsSheetStatus
from app.core.tenancy import TenantContext
from app.models.lc_terms_sheet import LcTermsSheet
from app.models.orders import SalesOrder
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.lc_terms_sheet import LcTermsLookupRepository, LcTermsSheetRepository
from app.repositories.orders import SalesOrderLineRepository, SalesOrderRepository
from app.repositories.sales import SalesQueryRepository
from app.rules.lc import terms_sheet as rules
from app.schemas.compose import GenerateRequest
from app.schemas.lc_terms_sheet import (
    LcTermsSheetCreate,
    LcTermsSheetRead,
    LcTermsSheetSent,
    LcTermsSheetUpdate,
    TermsClauseRead,
    TermsSheetComparison,
    TermsSheetRef,
)
from app.schemas.sales import GeneratedDocumentRef
from app.services.buyer_po_service import PlannedDocuments
from app.services.lc_terms_check import TermsSheetChecker, country_name
from app.services.numbering_service import NumberingService
from app.services.order_support import DocumentDrafter

SUBJECT = "sales_order"
CLOSED = frozenset({SalesOrderStatus.CLOSED.value, SalesOrderStatus.CANCELLED.value})
# Which clause each term belongs to (a person's change marks that clause's source).
FIELD_TAGS: dict[str, str] = {
    "applicable_rules": "40E",
    "currency": "32B",
    "amount": "32B",
    "tolerance_plus_pct": "39A",
    "tolerance_minus_pct": "39A",
    "expiry_date": "31D",
    "expiry_place": "31D",
    "expiry_country": "31D",
    "available_with_by": "41A",
    "draft_terms": "42C",
    "partial_shipments": "43P",
    "transhipment": "43T",
    "port_of_loading": "44E",
    "port_of_discharge": "44F",
    "latest_shipment_date": "44C",
    "goods_description": "45A",
    "documents": "46A",
    "additional_conditions": "47A",
    "presentation_days": "48",
    "confirmation": "49",
    "charges": "71D",
}


def wording() -> rules.Wording:
    t = copy.LC_TERMS
    return rules.Wording(
        rules=t["default_rules"],
        available=t["default_available"],
        confirmation=t["default_confirmation"],
        charges=t["default_charges"],
        expiry_place=t["default_expiry_place"],
        any_port=t["any_port_in"],
        conditions=(t["condition_third_party"], t["condition_dated_before"]),
    )


@dataclass(frozen=True)
class LcTermsRepositories:
    sheets: LcTermsSheetRepository
    lookups: LcTermsLookupRepository
    sales_orders: SalesOrderRepository
    sales_order_lines: SalesOrderLineRepository
    queries: SalesQueryRepository
    audit: AuditRepository
    events: EventRepository


class LcTermsSheetService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: LcTermsRepositories,
        numbering: NumberingService,
        *,
        drafter: DocumentDrafter,
        planned: PlannedDocuments | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self._drafter = drafter
        self._planned = planned

    # ------------------------------------------------------------ reads

    async def revisions(self, sales_order_id: uuid.UUID) -> builtins.list[LcTermsSheetRead]:
        so = await self._order(sales_order_id)
        rows = await self._r.sheets.for_order(so.id)
        return [await self._read(so, r) for r in rows]

    async def get(self, sales_order_id: uuid.UUID, sheet_id: uuid.UUID) -> LcTermsSheetRead:
        so = await self._order(sales_order_id)
        return await self._read(so, await self._sheet(so, sheet_id))

    async def comparison(self, lc_id: uuid.UUID) -> TermsSheetComparison:
        lc = await self._r.lookups.lc(lc_id)
        if lc is None:
            raise NotFoundError(copy.LETTERS_OF_CREDIT["not_found"])
        check = await TermsSheetChecker(self._r.sheets, self._r.lookups).check(lc)
        if check is None:
            return TermsSheetComparison(lc_id=lc.id, terms_sheet=None, deviations=[])
        refs = await self._r.lookups.sales_order_refs([check.sheet.sales_order_id])
        return TermsSheetComparison(
            lc_id=lc.id,
            terms_sheet=TermsSheetRef(
                id=check.sheet.id,
                ref=check.sheet.ref,
                revision_no=check.sheet.revision_no,
                status=TermsSheetStatus(check.sheet.status),
                sales_order_id=check.sheet.sales_order_id,
                sales_order_ref=refs.get(check.sheet.sales_order_id),
            ),
            deviations=check.deviations,
        )

    # ------------------------------------------------------------ writes

    async def create(self, sales_order_id: uuid.UUID, data: LcTermsSheetCreate) -> LcTermsSheetRead:
        so = await self._order(sales_order_id, lock=True)
        self._ensure_usable(so)
        terms, sources = rules.build_terms(await self._facts(so, data), wording())
        previous = await self._r.sheets.live(so.id, lock=True)
        last = await self._r.sheets.last(so.id)
        if data.expected_revision is not None and data.expected_revision != (
            last.revision_no if last else 0
        ):
            raise ConflictError(
                copy.LC_TERMS["superseded"], details={"code": "terms_sheet_revision_changed"}
            )
        if previous is not None:
            previous.status = TermsSheetStatus.SUPERSEDED.value
            previous.version += 1
            previous.updated_by = self._ctx.actor_id
            await self._r.sheets.flush()
        sheet = await self._r.sheets.add(
            LcTermsSheet(
                tenant_id=self._ctx.tenant_id,
                sales_order_id=so.id,
                # A revision keeps the sheet's number.
                ref=last.ref if last is not None else await self._numbering.next(LC_TERMS_SERIES),
                revision_no=(last.revision_no + 1) if last is not None else 1,
                status=TermsSheetStatus.DRAFT.value,
                terms=terms.model_dump(mode="json"),
                sources={k: v.value for k, v in sources.items()},
                notes=data.notes,
                version=1,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._generate(so, sheet)
        await self._log(
            so,
            sheet,
            AuditAction.CREATE,
            copy.LC_TERMS["created"].format(ref=sheet.ref, rev=sheet.revision_no, order=so.ref),
            "sales_order.lc_terms_prepared",
            {"lc_terms_sheet": {"from": None, "to": f"{sheet.ref} r{sheet.revision_no}"}},
        )
        return await self._fresh(so, sheet)

    async def update(
        self,
        sales_order_id: uuid.UUID,
        sheet_id: uuid.UUID,
        data: LcTermsSheetUpdate,
        *,
        expected_version: int,
    ) -> LcTermsSheetRead:
        so = await self._order(sales_order_id, lock=True)
        self._ensure_usable(so)
        sheet = await self._sheet(so, sheet_id, lock=True)
        if sheet.status != TermsSheetStatus.DRAFT.value:
            raise ConflictError(
                copy.LC_TERMS["not_draft"], details={"code": "terms_sheet_not_draft"}
            )
        ensure_version(expected_version, sheet.version)
        changes: dict[str, Any] = {}
        if data.terms is not None:
            new = data.terms
            if (
                new.expiry_date is not None
                and new.latest_shipment_date is not None
                and new.expiry_date <= new.latest_shipment_date
            ):
                raise UnprocessableError(
                    copy.LC_TERMS["expiry_before_shipment"],
                    details={"code": "expiry_before_shipment"},
                )
            old = sheet.terms
            fresh = new.model_dump(mode="json")
            sources = dict(sheet.sources or {})
            for field, tag in FIELD_TAGS.items():
                if old.get(field) != fresh.get(field):
                    sources[tag] = TermSource.PERSON.value
                    changes[f"lc_terms.{field}"] = {"from": old.get(field), "to": fresh.get(field)}
            sheet.terms = fresh
            sheet.sources = sources
        if "notes" in data.model_fields_set and data.notes != sheet.notes:
            changes["lc_terms.notes"] = {"from": sheet.notes, "to": data.notes}
            sheet.notes = data.notes
        sheet.version += 1
        sheet.updated_by = self._ctx.actor_id
        await self._r.sheets.flush()
        if data.terms is not None:
            await self._generate(so, sheet)
        await self._log(
            so,
            sheet,
            AuditAction.UPDATE,
            copy.LC_TERMS["updated"].format(ref=sheet.ref, rev=sheet.revision_no),
            "sales_order.lc_terms_updated",
            changes,
        )
        return await self._fresh(so, sheet)

    async def mark_sent(
        self,
        sales_order_id: uuid.UUID,
        sheet_id: uuid.UUID,
        data: LcTermsSheetSent,
        *,
        expected_version: int | None,
    ) -> LcTermsSheetRead:
        so = await self._order(sales_order_id, lock=True)
        sheet = await self._sheet(so, sheet_id, lock=True)
        if sheet.status == TermsSheetStatus.SENT.value:
            raise ConflictError(copy.LC_TERMS["already_sent"], details={"code": "already_sent"})
        if sheet.status != TermsSheetStatus.DRAFT.value:
            raise ConflictError(
                copy.LC_TERMS["superseded"], details={"code": "terms_sheet_superseded"}
            )
        if expected_version is not None:
            ensure_version(expected_version, sheet.version)
        now = clock.now()
        sent_at = data.sent_at or now
        if sent_at > now or sent_at < sheet.created_at:
            raise UnprocessableError(
                copy.LC_TERMS["sent_before_created"], details={"code": "sent_at_invalid"}
            )
        sheet.status = TermsSheetStatus.SENT.value
        sheet.sent_at = sent_at
        sheet.sent_by = self._ctx.actor_id
        sheet.version += 1
        sheet.updated_by = self._ctx.actor_id
        await self._log(
            so,
            sheet,
            AuditAction.UPDATE,
            copy.LC_TERMS["sent"].format(ref=sheet.ref, rev=sheet.revision_no),
            "sales_order.lc_terms_sent",
            {"lc_terms_sheet.status": {"from": TermsSheetStatus.DRAFT.value, "to": sheet.status}},
        )
        return await self._fresh(so, sheet)

    # ------------------------------------------------------------ helpers

    async def _facts(self, so: SalesOrder, data: LcTermsSheetCreate) -> rules.OrderFacts:
        company = await self._r.lookups.company(self._ctx.tenant_id)
        buyer = await self._r.lookups.party(so.customer_id)
        lines = await self._r.sales_order_lines.for_parent(so.id)
        planned = await self._planned.planned(so.id) if self._planned is not None else []
        assert so.total_amount is not None
        buyer_country = buyer.country if buyer else None
        pod = data.port_of_discharge or await self._r.lookups.destination_port(so.requirement_id)
        return rules.OrderFacts(
            ref=so.ref,
            pi_number=so.pi_number,
            pi_date=so.pi_date,
            currency=so.currency,
            total=so.total_amount,
            incoterm=so.incoterm,
            incoterm_place=so.incoterm_place,
            payment_method=so.payment_method,
            payment_terms=so.payment_terms,
            latest_ship_date=so.latest_ship_date,
            partial_shipment_allowed=so.partial_shipment_allowed,
            transhipment_allowed=so.transhipment_allowed,
            lines=tuple(
                rules.OrderLine(ln.description, ln.quantity - ln.cancelled_qty, ln.unit)
                for ln in lines
                if ln.quantity > ln.cancelled_qty
            ),
            seller_name=company.name,
            seller_country=company.country,
            seller_country_name=country_name(company.country),
            buyer_name=buyer.name if buyer else "",
            buyer_country_name=country_name(buyer_country),
            documents=tuple(rules.RequiredDoc(d.code, d.name) for d in planned),
            port_of_loading=data.port_of_loading,
            port_of_discharge=pod,
        )

    async def _generate(self, so: SalesOrder, sheet: LcTermsSheet) -> None:
        """The terms-sheet document through compose: a new version of the order's LC_TERMS
        document, numbered by the sheet."""
        await self._r.sheets.flush()
        generated = await self._drafter.generate(
            GenerateRequest(type=ComposeDocType.LC_TERMS, sales_order_id=so.id)
        )
        sheet.document_id = generated.document_id
        await self._r.sheets.flush()

    async def _order(self, sales_order_id: uuid.UUID, *, lock: bool = False) -> SalesOrder:
        so = await self._r.sales_orders.get_one(sales_order_id, lock=lock)
        if so is None:
            raise NotFoundError(
                copy.ORDERS["sales_order_not_found"],
                context={"sales_order_id": str(sales_order_id)},
            )
        return so

    @staticmethod
    def _ensure_usable(so: SalesOrder) -> None:
        if so.archived_at is not None:
            raise ConflictError(
                copy.RECORDS["subject_archived"], details={"code": "subject_archived"}
            )
        if so.status in CLOSED:
            raise ConflictError(
                copy.LC_TERMS["order_closed"].format(status=so.status),
                details={"code": "order_closed", "status": so.status},
            )
        if so.pricing_status != "complete" or so.total_amount is None:
            raise ConflictError(
                copy.LC_TERMS["not_priced"].format(missing=", ".join(so.pricing_missing) or "-"),
                details={"code": "order_not_priced"},
            )

    async def _sheet(
        self, so: SalesOrder, sheet_id: uuid.UUID, *, lock: bool = False
    ) -> LcTermsSheet:
        sheet = await (self._r.sheets.locked(sheet_id) if lock else self._r.sheets.get(sheet_id))
        if sheet is None or sheet.sales_order_id != so.id:
            raise NotFoundError(
                copy.LC_TERMS["not_found"], context={"lc_terms_sheet_id": str(sheet_id)}
            )
        return sheet

    async def _log(
        self,
        so: SalesOrder,
        sheet: LcTermsSheet,
        action: AuditAction,
        summary: str,
        event: str,
        changes: dict[str, Any],
    ) -> None:
        await self._r.sheets.flush()
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=summary[:500],
            changes=changes or None,
        )
        await self._r.events.append(
            self._ctx,
            type=event,
            subject_type=SUBJECT,
            subject_id=so.id,
            payload={
                "ref": so.ref,
                "lc_terms_sheet_id": str(sheet.id),
                "lc_terms_ref": sheet.ref,
                "revision_no": sheet.revision_no,
                "status": sheet.status,
            },
        )

    async def _fresh(self, so: SalesOrder, sheet: LcTermsSheet) -> LcTermsSheetRead:
        await self._r.sheets.flush()
        await self._r.sheets.refresh(sheet)
        return await self._read(so, sheet)

    async def _read(self, so: SalesOrder, sheet: LcTermsSheet) -> LcTermsSheetRead:
        terms = rules.LcTermsSheetTerms.model_validate(sheet.terms)
        sources = {k: TermSource(v) for k, v in (sheet.sources or {}).items()}
        document: GeneratedDocumentRef | None = None
        if sheet.status != TermsSheetStatus.SUPERSEDED.value:
            gen = await self._r.queries.latest_generated(
                ComposeDocType.LC_TERMS.value, sales_order_id=so.id
            )
            if gen is not None:
                versions = await self._r.queries.document_versions([gen.document_id])
                document = GeneratedDocumentRef(
                    generated_document_id=gen.id,
                    document_id=gen.document_id,
                    document_type_code=ComposeDocType(gen.document_type_code),
                    doc_number=gen.doc_number,
                    document_version=versions.get(gen.document_id, 1),
                    status=GeneratedStatus(gen.status),
                    created_at=gen.created_at,
                )
        clauses = [
            TermsClauseRead(tag=c.tag, label=c.label, text=c.text, source=sources.get(c.tag))
            for c in rules.printed_clauses(terms, copy.LC_TERMS_FIELD_LABELS)
        ]
        return LcTermsSheetRead(
            id=sheet.id,
            sales_order_id=sheet.sales_order_id,
            sales_order_ref=so.ref,
            ref=sheet.ref,
            revision_no=sheet.revision_no,
            status=TermsSheetStatus(sheet.status),
            terms=terms,
            clauses=clauses,
            sources=sources,
            notes=sheet.notes,
            document=document,
            document_id=sheet.document_id,
            sent_at=sheet.sent_at,
            sent_by=sheet.sent_by,
            created_at=sheet.created_at,
            updated_at=sheet.updated_at,
            version=sheet.version,
        )
