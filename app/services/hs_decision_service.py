"""A person approves, corrects or rejects a product's HS code (PRD-03b; ADR 0084 amendment 2).

The only path from a suggestion to the product. The code saved must be a full national code and a
tariff line in force on the classification date. The save itself is
`ProductCatalogService.put_classification`, in the same transaction, so its version check, audit
and event apply. Decisions are appended, never changed.

Order of answers: the product (404), archived (409), the run (404, 422, 409), the code (422), then
the saved classification's version (428/412).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Final

from app.core import clock
from app.core.constants import AuditAction, TradeDirection
from app.core.copy import PRODUCT_CATALOG
from app.core.copy.hs_decision import HS_DECISION
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.tenancy import TenantContext
from app.models.hs_classification import HsClassificationDecision, HsClassificationRun
from app.models.product import Product
from app.models.reference import TariffLine
from app.packs.registry import get_pack
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.hs_decision import HsDecisionRepository, HsRunReader
from app.repositories.product import ProductRepository
from app.repositories.product_catalog import ProductClassificationRepository
from app.repositories.reference import TariffRepository
from app.rules.hs_facts import facts_hash, product_facts
from app.schemas.hs_classification import (
    HsClassificationOverview,
    HsDecisionCreate,
    HsDecisionRead,
    HsDecisionResult,
    ReviewReason,
)
from app.schemas.product_catalog import ClassificationRead, ClassificationWrite
from app.services.hs_run_read import run_read
from app.services.product_catalog_service import ProductCatalogService
from app.services.subject_access import ensure_not_archived
from app.validators.hs import format_hs_code

SUBJECT: Final = "product"
EVENT: Final = "product.hs_decided"
MAX_DECISIONS: Final = 50

_ACTIONS: Final[dict[str, AuditAction]] = {
    "approved": AuditAction.APPROVE,
    "corrected": AuditAction.UPDATE,
    "rejected": AuditAction.REJECT,
}


class HsDecisionService:
    def __init__(
        self,
        ctx: TenantContext,
        *,
        products: ProductRepository,
        classifications: ProductClassificationRepository,
        catalog: ProductCatalogService,
        runs: HsRunReader,
        decisions: HsDecisionRepository,
        lines: TariffRepository,
        audit: AuditRepository,
        events: EventRepository,
    ) -> None:
        self._ctx = ctx
        self._products = products
        self._classifications = classifications
        self._catalog = catalog
        self._runs = runs
        self._decisions = decisions
        self._lines = lines
        self._audit = audit
        self._events = events

    async def overview(
        self, product_id: uuid.UUID, country: str, *, on: date | None
    ) -> HsClassificationOverview:
        as_of = on or clock.now().date()
        product = _found(await self._products.get(product_id), product_id)
        classification = await self._classification(product_id, country, on=as_of)
        run = await self._runs.latest(product_id, country)
        decisions = await self._decisions.recent(product_id, country, limit=MAX_DECISIONS)
        return HsClassificationOverview(
            country=country,
            classification=classification,
            latest_run=run_read(run) if run is not None else None,
            decisions=[_decision_read(d) for d in decisions],
            review_reasons=await self._review_reasons(product, country, classification, as_of),
        )

    async def decide(
        self, product_id: uuid.UUID, data: HsDecisionCreate, *, expected_version: int | None
    ) -> HsDecisionResult:
        on = data.on or clock.now().date()
        # Locked first: decisions on one product happen one after the other.
        product = _found(await self._products.get_for_update(product_id), product_id)
        ensure_not_archived(product.archived_at)
        current_hash = facts_hash(product_facts(product))
        run = None
        if data.run_id is not None:
            run = await self._run(data.run_id, product_id, data, on, current_hash)

        saved = await self._classifications.get_for_country(product_id, data.country)
        previous_code = saved.export_code if saved is not None else None
        line: TariffLine | None = None
        classification: ClassificationRead | None
        if data.code is None:
            classification = await self._classification(product_id, data.country, on=None)
        else:
            code = _full_code(data.country, data.code)
            if data.outcome == "approved":
                _ensure_offered(code, run)
            line = await self._line_in_force(data.country, code, on)
            classification, _ = await self._catalog.put_classification(
                product_id,
                data.country,
                ClassificationWrite(
                    export_code=code,
                    import_code=saved.import_code if saved is not None else None,
                    notes=saved.notes if saved is not None else None,
                ),
                expected_version=expected_version,
            )

        decision = HsClassificationDecision(
            tenant_id=self._ctx.tenant_id,
            product_id=product_id,
            run_id=data.run_id,
            country=data.country,
            classified_on=on,
            outcome=data.outcome,
            code=line.code if line is not None else None,
            previous_code=previous_code,
            reason=data.reason,
            facts_hash=current_hash,
            decided_by=self._ctx.actor_id,
            # Taken under the lock; the database default is when the transaction began, which can
            # put two waiting decisions in the wrong order.
            created_at=clock.now(),
        )
        if line is not None:  # left out otherwise: an explicit None is stored as JSON null
            decision.line = _line_json(line)
        await self._decisions.append(decision)
        await self._record(product, decision)
        return HsDecisionResult(decision=_decision_read(decision), classification=classification)

    # ---------------------------------------------------------------- checks

    async def _run(
        self,
        run_id: uuid.UUID,
        product_id: uuid.UUID,
        data: HsDecisionCreate,
        on: date,
        current_hash: str,
    ) -> HsClassificationRun:
        run = await self._runs.get(run_id)
        if run is None or run.product_id != product_id:
            raise NotFoundError(HS_DECISION["run_not_found"], details={"code": "hs_run_not_found"})
        if run.country != data.country:
            raise UnprocessableError(
                HS_DECISION["run_country_mismatch"].format(country=run.country),
                details={"code": "hs_run_country_mismatch", "field": "country"},
            )
        if run.classified_on != on:
            raise UnprocessableError(
                HS_DECISION["run_date_mismatch"].format(date=run.classified_on.isoformat()),
                details={"code": "hs_run_date_mismatch", "field": "on"},
            )
        if data.outcome == "rejected":
            latest = await self._decisions.recent(product_id, data.country, limit=1)
            if latest and latest[0].outcome == "rejected" and latest[0].run_id == run_id:
                raise ConflictError(
                    HS_DECISION["already_rejected"], details={"code": "hs_run_already_rejected"}
                )
        if run.facts_hash != current_hash:
            raise ConflictError(HS_DECISION["run_stale"], details={"code": "hs_run_stale"})
        return run

    async def _line_in_force(self, country: str, code: str, on: date) -> TariffLine:
        # A full code sorts before any longer one, so the first row is the code itself if in force.
        rows, _ = await self._lines.under_prefix(
            country=country, prefix=code, on=on, cursor=None, limit=1
        )
        if rows and rows[0].code == code:
            return rows[0]
        hs6 = code[:6]
        held = await self._lines.held_subheadings(country, [hs6])
        key = "code_not_in_force" if hs6 in held else "code_unconfirmed"
        raise UnprocessableError(
            HS_DECISION[key].format(
                code=format_hs_code(code),
                country=country,
                date=on.isoformat(),
                hs6=format_hs_code(hs6),
            ),
            details={"code": f"hs_{key}", "field": "code"},
        )

    # ---------------------------------------------------------------- reads

    async def _classification(
        self, product_id: uuid.UUID, country: str, *, on: date | None
    ) -> ClassificationRead | None:
        """The product is known to exist, so not found means no codes in this country."""
        try:
            return await self._catalog.get_classification(product_id, country, on=on)
        except NotFoundError:
            return None

    async def _review_reasons(
        self,
        product: Product,
        country: str,
        classification: ClassificationRead | None,
        on: date,
    ) -> list[ReviewReason]:
        saved = classification.export_tariff if classification is not None else None
        if saved is None:
            return []
        decision = await self._decisions.latest_with_code(product.id, country)
        if decision is None or decision.code != saved.code:
            return []  # the saved code was set another way since
        reasons: list[ReviewReason] = []
        if decision.facts_hash != facts_hash(product_facts(product)):
            reasons.append("facts_changed")
        if saved.code not in await self._lines.in_force(country, [saved.code], on):
            reasons.append("line_not_in_force")
        return reasons

    async def _record(self, product: Product, decision: HsClassificationDecision) -> None:
        what = f"HS code {format_hs_code(decision.code)}" if decision.code else "HS suggestion"
        prefix = f"hs_decision.{decision.country}"
        changes: dict[str, Any] = {f"{prefix}.outcome": {"from": None, "to": decision.outcome}}
        if decision.reason is not None:
            changes[f"{prefix}.reason"] = {"from": None, "to": decision.reason}
        await self._audit.record(
            self._ctx,
            action=_ACTIONS[decision.outcome],
            subject_type=SUBJECT,
            subject_id=product.id,
            summary=f"{what} for {decision.country} {decision.outcome} on {product.sku}",
            changes=changes,
        )
        await self._events.append(
            self._ctx,
            type=EVENT,
            subject_type=SUBJECT,
            subject_id=product.id,
            payload={
                "decision_id": str(decision.id),
                "run_id": str(decision.run_id) if decision.run_id else None,
                "country": decision.country,
                "outcome": decision.outcome,
                "code": decision.code,
                "previous_code": decision.previous_code,
            },
        )


def _found(product: Product | None, product_id: uuid.UUID) -> Product:
    if product is None:
        raise NotFoundError(
            PRODUCT_CATALOG["product_not_found"], context={"product_id": str(product_id)}
        )
    return product


def _full_code(country: str, raw: str) -> str:
    pack = get_pack(country)
    result = pack.validate_tariff_code(raw, TradeDirection.EXPORT)
    if not result.ok or result.value is None:
        raise UnprocessableError(
            HS_DECISION["code_not_full"].format(
                code=raw,
                schedule=pack.tariff.name_for(TradeDirection.EXPORT),
                message=result.message,
            ),
            details={
                "code": "hs_code_not_full",
                "field": "code",
                "issues": [{"code": i.code.value, "message": i.message} for i in result.errors],
            },
        )
    return result.value


def _ensure_offered(code: str, run: HsClassificationRun | None) -> None:
    offered = {o["line"]["code"] for o in run.options} if run is not None else set()
    if code not in offered:
        raise UnprocessableError(
            HS_DECISION["code_not_offered"].format(code=format_hs_code(code)),
            details={"code": "hs_code_not_offered", "field": "code"},
        )


def _line_json(line: TariffLine) -> dict[str, Any]:
    return {
        "code": line.code,
        "description": line.description,
        "edition": line.edition,
        "valid_from": line.valid_from.isoformat(),
        "valid_to": line.valid_to.isoformat() if line.valid_to is not None else None,
    }


def _decision_read(d: HsClassificationDecision) -> HsDecisionRead:
    line = d.line or {}
    return HsDecisionRead.model_validate(
        {
            "id": d.id,
            "run_id": d.run_id,
            "country": d.country,
            "classified_on": d.classified_on,
            "outcome": d.outcome,
            "code": d.code,
            "formatted": format_hs_code(d.code) if d.code else None,
            "previous_code": d.previous_code,
            "reason": d.reason,
            "description": line.get("description"),
            "edition": line.get("edition"),
            "decided_by": d.decided_by,
            "decided_at": d.created_at,
        }
    )
