"""Quality checks (QC-01, QC-02; ADR 0135).

An inspection tests one batch of a product against one spec version (active or superseded, never
a draft), linked to a purchase-order line (goods received), a shipment line (goods leaving) and
optionally a lot or goods receipt of the stock module (references kept as given until it exists).

- Results are entered per spec parameter (`PATCH … {results}` upserts; `result: null` removes) and
  judged deterministically (`app.services.quality.evaluation`): pass, fail, reported, or "needs a
  decision". The inspection's outcome is pass, fail or incomplete and is kept current.
- Results read by AI from a supplier's certificate of analysis carry their evidence (the document
  field) and wait for a person: confirming (`confirmed: true`) or correcting the value clears it.
- `status: completed` locks the results and the outcome (no result may still need a person);
  `status: cancelled` needs a reason. A completed check still takes a disposition (accept,
  reject, hold); accepting failed goods needs a reason (a concession).

Every write is audited on the inspection with field changes and emits an `inspection.*` event.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, NoReturn

from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.quality_constants import (
    FROZEN_SPEC_STATUSES,
    INSPECTION_SERIES,
    INSPECTION_SUBJECT,
    Disposition,
    InspectionOutcome,
    InspectionStatus,
    InspectionType,
    ResultOutcome,
    ResultSource,
    ResultsSource,
    SpecStatus,
)
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.product import Product
from app.models.quality import Inspection, InspectionResult, ProductSpec, ProductSpecParameter
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.quality import QualityRepositories
from app.schemas.quality import (
    CoaRef,
    InspectionCreate,
    InspectionFilters,
    InspectionPage,
    InspectionRead,
    InspectionSummary,
    InspectionUpdate,
    ResultCounts,
    ResultIn,
    ResultRead,
)
from app.services.numbering_service import NumberingService
from app.services.product_spec_service import product_grade, rule_of
from app.services.quality.evaluation import evaluate, inspection_outcome
from app.services.quality.formatting import specification_text
from app.services.record_support import jsonable
from app.services.subject_access import ensure_not_archived

_HEADER = (
    "inspection_type",
    "results_source",
    "inspected_on",
    "agency_party_id",
    "inspector_name",
    "batch_number",
    "manufactured_on",
    "expires_on",
    "quantity",
    "quantity_unit",
    "sample_reference",
    "purchase_order_id",
    "purchase_order_line_id",
    "shipment_id",
    "shipment_line_id",
    "lot_id",
    "goods_receipt_id",
    "supplier_coa_document_id",
    "notes",
)
_LINK_FIELDS = frozenset(
    {
        "purchase_order_id",
        "purchase_order_line_id",
        "lot_id",
        "shipment_id",
        "shipment_line_id",
        "agency_party_id",
        "supplier_coa_document_id",
    }
)
# What a completed check still takes.
_AFTER_COMPLETION = frozenset({"disposition", "disposition_reason", "notes"})


def _refuse(key: str, code: str, **params: str) -> NoReturn:
    raise ConflictError(copy.QUALITY[key].format(**params), details={"code": code})


def _invalid(key: str, code: str, **params: str) -> NoReturn:
    raise UnprocessableError(copy.QUALITY[key].format(**params), details={"code": code})


@dataclass(frozen=True)
class ResultChange:
    """What one parameter's result became (for the audit)."""

    parameter: str
    before: str | None
    after: str | None


def counts(
    parameters: Sequence[ProductSpecParameter], results: Mapping[uuid.UUID, InspectionResult]
) -> ResultCounts:
    outcomes = [results[p.id].outcome for p in parameters if p.id in results]
    return ResultCounts(
        parameters=len(parameters),
        passed=outcomes.count(ResultOutcome.PASS.value),
        failed=outcomes.count(ResultOutcome.FAIL.value),
        reported=outcomes.count(ResultOutcome.REPORTED.value),
        not_evaluated=outcomes.count(ResultOutcome.NOT_EVALUATED.value),
        missing=sum(1 for p in parameters if p.required and p.id not in results),
        needs_review=sum(1 for r in results.values() if r.needs_review),
    )


def outcome_of(
    parameters: Sequence[ProductSpecParameter], results: Mapping[uuid.UUID, InspectionResult]
) -> InspectionOutcome:
    return inspection_outcome(
        [(p.id, p.required) for p in parameters],
        {pid: ResultOutcome(r.outcome) for pid, r in results.items()},
    )


class InspectionService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: QualityRepositories,
        numbering: NumberingService,
        audit: AuditRepository,
        events: EventRepository,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self._audit = audit
        self._events = events

    # ================================================================ reads

    async def list(
        self, filters: InspectionFilters, *, cursor: str | None, limit: int | None
    ) -> InspectionPage:
        rows, next_cursor = await self._r.inspections.search(filters, cursor=cursor, limit=limit)
        return InspectionPage(items=await self._summaries(rows), next_cursor=next_cursor)

    async def get(self, inspection_id: uuid.UUID) -> InspectionRead:
        return await self.read(await self._inspection(inspection_id))

    async def latest_for_lot(self, lot_id: uuid.UUID) -> InspectionSummary | None:
        """The newest completed quality check of a lot (the stock module's seam, ADR 0135)."""
        row = await self._r.inspections.latest_for_lot(lot_id)
        return (await self._summaries([row]))[0] if row is not None else None

    # ================================================================ create

    async def create(self, data: InspectionCreate) -> InspectionRead:
        product = await self._r.lookups.product(data.product_id)
        if product is None:
            raise NotFoundError(
                copy.PRODUCT_CATALOG["product_not_found"],
                context={"product_id": str(data.product_id)},
            )
        ensure_not_archived(product.archived_at)
        inspected_on = data.inspected_on or clock.now().date()
        spec = (
            await self._given_spec(product, data.spec_id)
            if data.spec_id is not None
            else await self._spec_on(product, inspected_on)
        )
        values = data.model_dump(include=set(_HEADER))
        values["inspected_on"] = inspected_on
        await self._check_links(product, values)
        inspection = await self._r.inspections.add(
            Inspection(
                tenant_id=self._ctx.tenant_id,
                ref=await self._numbering.next(INSPECTION_SERIES),
                product_id=product.id,
                spec_id=spec.id,
                status=InspectionStatus.DRAFT.value,
                outcome=InspectionOutcome.INCOMPLETE.value,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **values,
            )
        )
        parameters = await self._r.parameters.for_spec(spec.id)
        results: dict[uuid.UUID, InspectionResult] = {}
        changed = await self._apply_results(inspection, parameters, results, data.results)
        inspection.outcome = outcome_of(parameters, results).value
        await self._r.inspections.flush()
        await self._r.inspections.refresh(inspection)
        await self._audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=INSPECTION_SUBJECT,
            subject_id=inspection.id,
            summary=copy.QUALITY["inspection_created"].format(ref=inspection.ref, sku=product.sku)[
                :500
            ],
            changes={
                **changes_between({}, self._audit_view(inspection)),
                **_result_changes(changed),
            },
        )
        await self._lot_history(inspection)
        await self._events.append(
            self._ctx,
            type="inspection.created",
            subject_type=INSPECTION_SUBJECT,
            subject_id=inspection.id,
            payload={
                "ref": inspection.ref,
                "product_id": str(product.id),
                "spec_id": str(spec.id),
                "outcome": inspection.outcome,
            },
        )
        return await self.read(inspection)

    # ================================================================ update

    async def update(
        self, inspection_id: uuid.UUID, data: InspectionUpdate, *, expected_version: int
    ) -> InspectionRead:
        inspection = await self._inspection(inspection_id, lock=True)
        ensure_version(expected_version, inspection.version)
        sent = data.model_dump(exclude_unset=True)
        status = InspectionStatus(inspection.status)
        if status is InspectionStatus.CANCELLED:
            _refuse(
                "inspection_closed",
                "inspection_closed",
                status=copy.INSPECTION_STATUS_LABELS[status.value].lower(),
            )
        if status is InspectionStatus.COMPLETED:
            allowed = set(_AFTER_COMPLETION)
            if sent.get("status") == InspectionStatus.CANCELLED.value:
                allowed |= {"status", "cancel_reason"}
            if set(sent) - allowed:
                _refuse(
                    "inspection_closed",
                    "inspection_closed",
                    status=copy.INSPECTION_STATUS_LABELS[status.value].lower(),
                )
        product = await self._r.lookups.product(inspection.product_id)
        assert product is not None
        previous_lot = inspection.lot_id
        before = self._audit_view(inspection)
        results = {
            r.spec_parameter_id: r for r in await self._r.results.for_inspection(inspection.id)
        }

        if "spec_id" in sent and sent["spec_id"] != inspection.spec_id:
            if sent["spec_id"] is None:
                _invalid("spec_not_in_force", "spec_required")
            if results:
                _refuse("inspection_spec_change", "inspection_spec_change")
            spec = await self._given_spec(product, sent["spec_id"])
            inspection.spec_id = spec.id
        header = {k: v for k, v in sent.items() if k in _HEADER}
        if header:
            merged = {f: getattr(inspection, f) for f in _HEADER} | header
            if (merged["quantity"] is None) != (merged["quantity_unit"] is None):
                raise UnprocessableError(
                    copy.QUALITY["inspection_quantity_unit"], details={"code": "quantity_unit"}
                )
            if (
                merged["manufactured_on"]
                and merged["expires_on"]
                and merged["manufactured_on"] > merged["expires_on"]
            ):
                raise UnprocessableError(
                    copy.QUALITY["inspection_shelf_life"], details={"code": "shelf_life_order"}
                )
            if merged["inspected_on"] is None:
                merged["inspected_on"] = inspection.inspected_on
            for line, head in (
                ("purchase_order_line_id", "purchase_order_id"),
                ("shipment_line_id", "shipment_id"),
            ):
                if line in header and head not in header:
                    merged[head] = None  # taken from the line
            if set(header) & _LINK_FIELDS:
                await self._check_links(product, merged)
            for field in _HEADER:
                setattr(inspection, field, merged[field])

        parameters = await self._r.parameters.for_spec(inspection.spec_id)
        changed: builtins.list[ResultChange] = []
        if data.results is not None:
            changed = await self._apply_results(inspection, parameters, results, data.results)
        if status is InspectionStatus.DRAFT:
            inspection.outcome = outcome_of(parameters, results).value

        event = "inspection.updated"
        summary = copy.QUALITY["inspection_updated"].format(ref=inspection.ref)
        if "disposition" in sent or "disposition_reason" in sent:
            self._set_disposition(inspection, sent)
        if data.status is InspectionStatus.COMPLETED:
            if status is not InspectionStatus.DRAFT:
                _refuse("inspection_status_change", "inspection_status_change")
            self._complete(inspection, results)
            event = "inspection.completed"
            summary = copy.QUALITY["inspection_completed"].format(
                ref=inspection.ref,
                outcome=copy.INSPECTION_OUTCOME_LABELS[inspection.outcome].lower(),
            )
        elif data.status is InspectionStatus.CANCELLED:
            if data.cancel_reason is None:
                _invalid("inspection_reason_required", "cancel_reason_required")
            inspection.status = InspectionStatus.CANCELLED.value
            inspection.cancelled_at = clock.now()
            inspection.cancel_reason = data.cancel_reason
            event = "inspection.cancelled"
            summary = copy.QUALITY["inspection_cancelled"].format(
                ref=inspection.ref, reason=data.cancel_reason
            )
        inspection.version += 1
        inspection.updated_by = self._ctx.actor_id
        await self._r.inspections.flush()
        await self._r.inspections.refresh(inspection)
        diff = {**changes_between(before, self._audit_view(inspection)), **_result_changes(changed)}
        diff.pop("version", None)
        if diff:
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=INSPECTION_SUBJECT,
                subject_id=inspection.id,
                summary=summary[:500],
                changes=diff,
            )
            await self._lot_history(inspection, previous_lot)
            await self._events.append(
                self._ctx,
                type=event,
                subject_type=INSPECTION_SUBJECT,
                subject_id=inspection.id,
                payload={
                    "ref": inspection.ref,
                    "status": inspection.status,
                    "outcome": inspection.outcome,
                    "fields": sorted(diff),
                },
            )
        return await self.read(inspection)

    def _complete(
        self, inspection: Inspection, results: Mapping[uuid.UUID, InspectionResult]
    ) -> None:
        if not results:
            _refuse("inspection_no_results", "inspection_no_results")
        waiting = sum(1 for r in results.values() if r.needs_review)
        if waiting:
            _refuse("inspection_unreviewed", "results_need_review", count=str(waiting))
        self._ensure_concession(inspection)
        inspection.status = InspectionStatus.COMPLETED.value
        inspection.completed_at = clock.now()
        inspection.completed_by = self._ctx.actor_id

    def _set_disposition(self, inspection: Inspection, sent: dict[str, Any]) -> None:
        if "disposition" in sent:
            inspection.disposition = sent["disposition"]
        if "disposition_reason" in sent:
            inspection.disposition_reason = sent["disposition_reason"]
        if inspection.disposition is None:
            inspection.disposition_reason = None
        self._ensure_concession(inspection)

    @staticmethod
    def _ensure_concession(inspection: Inspection) -> None:
        """Accepting goods that didn't pass needs a reason (a concession)."""
        if (
            inspection.disposition == Disposition.ACCEPTED.value
            and inspection.outcome != InspectionOutcome.PASS.value
            and not inspection.disposition_reason
        ):
            _invalid("inspection_concession", "concession_reason_required")

    # ================================================================ results

    async def _apply_results(
        self,
        inspection: Inspection,
        parameters: Sequence[ProductSpecParameter],
        results: dict[uuid.UUID, InspectionResult],
        inputs: Sequence[ResultIn],
    ) -> builtins.list[ResultChange]:
        by_id = {p.id: p for p in parameters}
        seen: set[uuid.UUID] = set()
        for item in inputs:
            if item.spec_parameter_id not in by_id:
                _invalid("inspection_parameter_unknown", "parameter_unknown")
            if item.spec_parameter_id in seen:
                _invalid("inspection_parameter_twice", "parameter_twice")
            seen.add(item.spec_parameter_id)
        changes: builtins.list[ResultChange] = []
        removed: builtins.list[InspectionResult] = []
        added: builtins.list[InspectionResult] = []
        now = clock.now()
        for item in inputs:
            param = by_id[item.spec_parameter_id]
            current = results.get(param.id)
            before = _shown(current)
            if item.result is None:
                if current is not None:
                    removed.append(results.pop(param.id))
                    changes.append(ResultChange(param.name, before, None))
                continue
            if current is None:
                current = InspectionResult(
                    tenant_id=self._ctx.tenant_id,
                    inspection_id=inspection.id,
                    spec_parameter_id=param.id,
                    source=ResultSource.MANUAL.value,
                    needs_review=False,
                    created_by=self._ctx.actor_id,
                )
                results[param.id] = current
                added.append(current)
            same = current.result_text == item.result and (current.result_unit or None) == (
                item.unit or None
            )
            if not same:
                current.result_text = item.result
                current.result_unit = item.unit
                if current.source == ResultSource.AI.value or current.needs_review:
                    # A person replaced what AI read: their value, still linked to the evidence.
                    current.source = ResultSource.MANUAL.value
            if current.needs_review and (item.confirmed or not same):
                current.needs_review = False
                current.reviewed_at = now
                current.reviewed_by = self._ctx.actor_id
            if "remarks" in item.model_fields_set:
                current.remarks = item.remarks
            _judge(current, param)
            current.updated_by = self._ctx.actor_id
            after = _shown(current)
            if after != before:
                changes.append(ResultChange(param.name, before, after))
        if removed:
            await self._r.results.remove(removed)
        await self._r.results.add_all(added)
        return changes

    async def put_read_results(
        self,
        inspection: Inspection,
        parameters: Sequence[ProductSpecParameter],
        readings: Mapping[uuid.UUID, tuple[str, str | None, uuid.UUID, uuid.UUID, bool]],
    ) -> tuple[builtins.list[str], builtins.list[ResultChange]]:
        """Results from a received document's fields (AI-read or entered there by a person):
        `readings[parameter id] = (value, unit, document id, field id, human)`. A result a person
        entered or checked here is kept. Returns the parameters kept and the changes."""
        results = {
            r.spec_parameter_id: r for r in await self._r.results.for_inspection(inspection.id)
        }
        by_id = {p.id: p for p in parameters}
        kept: builtins.list[str] = []
        changes: builtins.list[ResultChange] = []
        added: builtins.list[InspectionResult] = []
        for pid, (value, unit, document_id, field_id, human) in readings.items():
            param = by_id[pid]
            current = results.get(pid)
            if current is not None and (
                current.source == ResultSource.MANUAL.value
                or (current.reviewed_at is not None and not current.needs_review)
            ):
                kept.append(param.name)
                continue
            before = _shown(current)
            if current is None:
                current = InspectionResult(
                    tenant_id=self._ctx.tenant_id,
                    inspection_id=inspection.id,
                    spec_parameter_id=pid,
                    created_by=self._ctx.actor_id,
                )
                results[pid] = current
                added.append(current)
            current.result_text = value[:200]
            current.result_unit = unit[:20] if unit else None
            current.source = (ResultSource.DOCUMENT if human else ResultSource.AI).value
            current.document_id = document_id
            current.document_field_id = field_id
            current.needs_review = not human
            current.reviewed_at = None
            current.reviewed_by = None
            _judge(current, param)
            current.updated_by = self._ctx.actor_id
            after = _shown(current)
            if after != before:
                changes.append(ResultChange(param.name, before, after))
        await self._r.results.add_all(added)
        await self._r.results.flush()
        inspection.outcome = outcome_of(parameters, results).value
        return kept, changes

    # ================================================================ rules and lookups

    async def _inspection(self, inspection_id: uuid.UUID, *, lock: bool = False) -> Inspection:
        row = await self._r.inspections.get_one(inspection_id, lock=lock)
        if row is None:
            raise NotFoundError(
                copy.QUALITY["inspection_not_found"],
                context={"inspection_id": str(inspection_id)},
            )
        return row

    async def require(self, inspection_id: uuid.UUID, *, lock: bool = False) -> Inspection:
        return await self._inspection(inspection_id, lock=lock)

    async def _given_spec(self, product: Product, spec_id: uuid.UUID) -> ProductSpec:
        spec = await self._r.specs.get(spec_id)
        if spec is None or spec.product_id != product.id:
            _invalid("inspection_product_mismatch", "spec_other_product", what="specification")
        if SpecStatus(spec.status) not in FROZEN_SPEC_STATUSES:
            _invalid("spec_not_in_force", "spec_not_in_force")
        ensure_not_archived(spec.archived_at)
        return spec

    async def _spec_on(self, product: Product, on: date) -> ProductSpec:
        candidates = await self._r.specs.applying_on(product.id, on)
        if not candidates:
            _invalid("spec_none_on_date", "spec_none_on_date", date=on.isoformat())
        grades = {s.grade for s in candidates}
        if len(grades) > 1:
            own = [s for s in candidates if s.grade == product_grade(product)]
            if not own:
                _invalid("spec_choose", "spec_choose")
            candidates = own
        return candidates[0]

    async def _lot_history(
        self, inspection: Inspection, previous_lot: uuid.UUID | None = None
    ) -> None:
        """Keep QC visible beside stock movements. Detailed results stay on the inspection."""
        if previous_lot is not None and previous_lot != inspection.lot_id:
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SubjectType.LOT.value,
                subject_id=previous_lot,
                summary=copy.QUALITY["inspection_lot_unlinked"].format(ref=inspection.ref),
            )
        if inspection.lot_id is None:
            return
        summary = copy.QUALITY["inspection_lot_changed"].format(
            ref=inspection.ref,
            status=copy.INSPECTION_STATUS_LABELS[inspection.status].lower(),
            outcome=copy.INSPECTION_OUTCOME_LABELS[inspection.outcome].lower(),
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SubjectType.LOT.value,
            subject_id=inspection.lot_id,
            summary=summary,
        )

    async def _check_links(self, product: Product, values: dict[str, Any]) -> None:
        """Lines belong to their headers (a header is taken from its line when not given), and
        the goods on them are this product."""
        lk = self._r.lookups
        lot_id = values.get("lot_id")
        if lot_id is not None:
            lot_product = await lk.lot_product(lot_id)
            if lot_product is None:
                raise UnprocessableError(
                    copy.BUYING["lot_not_found"], details={"code": "lot_not_found"}
                )
            if lot_product != product.id:
                _invalid("inspection_product_mismatch", "lot_product", what="lot")
        line_id = values.get("purchase_order_line_id")
        if line_id is not None:
            line = await lk.purchase_order_line(line_id)
            if line is None:
                _invalid("inspection_line_not_found", "po_line_not_found", what="purchase order")
            if values.get("purchase_order_id") not in (None, line.header_id):
                _invalid("inspection_line_not_found", "po_line_not_found", what="purchase order")
            if line.product_id is not None and line.product_id != product.id:
                _invalid(
                    "inspection_product_mismatch", "po_line_product", what="purchase order line"
                )
            values["purchase_order_id"] = line.header_id
        elif (
            values.get("purchase_order_id") is not None
            and await lk.purchase_order(values["purchase_order_id"]) is None
        ):
            _invalid("inspection_po_not_found", "po_not_found")
        line_id = values.get("shipment_line_id")
        if line_id is not None:
            line = await lk.shipment_line(line_id)
            if line is None:
                _invalid("inspection_line_not_found", "shipment_line_not_found", what="shipment")
            if values.get("shipment_id") not in (None, line.header_id):
                _invalid("inspection_line_not_found", "shipment_line_not_found", what="shipment")
            if line.product_id is not None and line.product_id != product.id:
                _invalid(
                    "inspection_product_mismatch", "shipment_line_product", what="shipment line"
                )
            values["shipment_id"] = line.header_id
        elif (
            values.get("shipment_id") is not None
            and await lk.shipment(values["shipment_id"]) is None
        ):
            _invalid("inspection_shipment_not_found", "shipment_not_found")
        agency = values.get("agency_party_id")
        if agency is not None and agency not in await lk.parties([agency]):
            _invalid("inspection_agency_not_found", "agency_not_found")
        document = values.get("supplier_coa_document_id")
        if document is not None:
            found = await lk.documents([document])
            if document not in found or found[document].archived_at is not None:
                _invalid("inspection_document_not_found", "document_not_found")

    # ================================================================ reads

    async def read(self, inspection: Inspection) -> InspectionRead:
        [summary] = await self._summaries([inspection])
        parameters = await self._r.parameters.for_spec(inspection.spec_id)
        results = {
            r.spec_parameter_id: r for r in await self._r.results.for_inspection(inspection.id)
        }
        agency = (
            (await self._r.lookups.parties([inspection.agency_party_id])).get(
                inspection.agency_party_id
            )
            if inspection.agency_party_id
            else None
        )
        coa = (await self._r.inspections.coa_documents([inspection.id])).get(inspection.id)
        coa_ref = None
        if coa is not None:
            docs = await self._r.lookups.documents([coa.document_id])
            doc = docs.get(coa.document_id)
            coa_ref = CoaRef(
                document_id=coa.document_id,
                generated_document_id=coa.id,
                doc_number=coa.doc_number,
                status=coa.status,
                locked=doc is not None and doc.locked_at is not None,
            )
        return InspectionRead(
            **summary.model_dump(),
            disposition_reason=inspection.disposition_reason,
            agency_party_id=inspection.agency_party_id,
            agency_name=agency.name if agency else None,
            inspector_name=inspection.inspector_name,
            manufactured_on=inspection.manufactured_on,
            expires_on=inspection.expires_on,
            quantity=inspection.quantity,
            quantity_unit=inspection.quantity_unit,
            sample_reference=inspection.sample_reference,
            purchase_order_line_id=inspection.purchase_order_line_id,
            shipment_line_id=inspection.shipment_line_id,
            supplier_coa_document_id=inspection.supplier_coa_document_id,
            notes=inspection.notes,
            results=[_result_read(p, results.get(p.id)) for p in parameters],
            coa=coa_ref,
            completed_at=inspection.completed_at,
            completed_by=inspection.completed_by,
            cancelled_at=inspection.cancelled_at,
            cancel_reason=inspection.cancel_reason,
            updated_at=inspection.updated_at,
        )

    async def _summaries(self, rows: Sequence[Inspection]) -> builtins.list[InspectionSummary]:
        products = await self._r.lookups.products([r.product_id for r in rows])
        specs = await self._r.specs.by_ids([r.spec_id for r in rows])
        params = await self._r.parameters.for_specs(list(specs))
        results = await self._r.results.for_inspections([r.id for r in rows])
        out: builtins.list[InspectionSummary] = []
        for r in rows:
            product, spec = products[r.product_id], specs[r.spec_id]
            by_param = {x.spec_parameter_id: x for x in results.get(r.id, [])}
            out.append(
                InspectionSummary(
                    id=r.id,
                    ref=r.ref,
                    product_id=r.product_id,
                    product_sku=product.sku,
                    product_name=product.name,
                    spec_id=r.spec_id,
                    spec_grade=spec.grade,
                    spec_revision=spec.revision,
                    inspection_type=InspectionType(r.inspection_type),
                    results_source=ResultsSource(r.results_source),
                    status=InspectionStatus(r.status),
                    status_label=copy.INSPECTION_STATUS_LABELS[r.status],
                    outcome=InspectionOutcome(r.outcome),
                    outcome_label=copy.INSPECTION_OUTCOME_LABELS[r.outcome],
                    disposition=Disposition(r.disposition) if r.disposition else None,
                    inspected_on=r.inspected_on,
                    batch_number=r.batch_number,
                    purchase_order_id=r.purchase_order_id,
                    shipment_id=r.shipment_id,
                    lot_id=r.lot_id,
                    goods_receipt_id=r.goods_receipt_id,
                    counts=counts(params.get(spec.id, []), by_param),
                    version=r.version,
                    created_at=r.created_at,
                )
            )
        return out

    async def record_read(
        self, inspection: Inspection, changes: Sequence[ResultChange], *, document_name: str
    ) -> None:
        """Audit and event after AI read a supplier's certificate into the results."""
        inspection.version += 1
        inspection.updated_by = self._ctx.actor_id
        await self._r.inspections.flush()
        await self._r.inspections.refresh(inspection)
        summary = copy.QUALITY["supplier_coa_read"].format(count=len(changes), name=document_name)
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=INSPECTION_SUBJECT,
            subject_id=inspection.id,
            summary=summary[:500],
            changes=_result_changes(changes) or None,
        )
        await self._lot_history(inspection, inspection.lot_id)
        await self._events.append(
            self._ctx,
            type="inspection.results_read",
            subject_type=INSPECTION_SUBJECT,
            subject_id=inspection.id,
            payload={"ref": inspection.ref, "results": len(changes), "outcome": inspection.outcome},
        )

    @staticmethod
    def _audit_view(inspection: Inspection) -> dict[str, Any]:
        view = {f: jsonable(getattr(inspection, f)) for f in _HEADER}
        view.update(
            spec_id=jsonable(inspection.spec_id),
            status=inspection.status,
            outcome=inspection.outcome,
            disposition=inspection.disposition,
            disposition_reason=inspection.disposition_reason,
            cancel_reason=inspection.cancel_reason,
        )
        return view


def _judge(result: InspectionResult, param: ProductSpecParameter) -> None:
    ev = evaluate(rule_of(param), result.result_text, result.result_unit)
    result.outcome = ev.outcome.value
    result.outcome_reason = ev.reason
    result.result_value = ev.value


def _shown(result: InspectionResult | None) -> str | None:
    if result is None:
        return None
    unit = f" {result.result_unit}" if result.result_unit else ""
    review = " (needs review)" if result.needs_review else ""
    return f"{result.result_text}{unit} [{result.outcome}]{review}"


def _result_changes(changes: Sequence[ResultChange]) -> dict[str, dict[str, Any]]:
    return {f"result.{c.parameter}": {"from": c.before, "to": c.after} for c in changes}


def _result_read(param: ProductSpecParameter, r: InspectionResult | None) -> ResultRead:
    rule = rule_of(param)
    outcome = ResultOutcome(r.outcome) if r else None
    return ResultRead(
        spec_parameter_id=param.id,
        parameter=param.name,
        method=param.method,
        unit=param.unit,
        specification=specification_text(rule),
        required=param.required,
        result_id=r.id if r else None,
        result=r.result_text if r else None,
        result_unit=r.result_unit if r else None,
        value=r.result_value if r else None,
        outcome=outcome,
        outcome_label=copy.RESULT_OUTCOME_LABELS[outcome.value] if outcome else None,
        reason=r.outcome_reason if r else None,
        reason_label=copy.RESULT_REASONS.get(r.outcome_reason or "") if r else None,
        source=ResultSource(r.source) if r else None,
        document_id=r.document_id if r else None,
        document_field_id=r.document_field_id if r else None,
        needs_review=bool(r and r.needs_review),
        reviewed_at=r.reviewed_at if r else None,
        reviewed_by=r.reviewed_by if r else None,
        remarks=r.remarks if r else None,
    )
