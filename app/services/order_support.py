"""Shared plumbing for the commercial services: repositories bundle, audit + events, pricing glue,
cost redaction (ADR 0025), master-data checks, boards, and the builders that more than one
service uses (a quotation from a requirement, a sales order from a quotation, purchase orders from
a sales order).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel

from app.core import clock, copy
from app.core.access_policy import (
    PO_AMOUNTS,
    PO_LINE_AMOUNTS,
    AccessPolicy,
    FieldClass,
    HiddenField,
    SensitiveResource,
    field_visible,
)
from app.core.buying_constants import ReceiptStatus
from app.core.compose_constants import ComposeDocType, GeneratedStatus
from app.core.constants import AuditAction, PartyRole, Role
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.http import ensure_version, parse_if_match
from app.core.order_constants import (
    IncotermCode,
    PricingStatus,
    RequirementStatus,
    SalesOrderStatus,
)
from app.core.pagination import encode_cursor
from app.core.permissions import Permission
from app.core.sales_constants import MarginApprovalStatus
from app.core.tenancy import TenantContext
from app.models.compose import GeneratedDocument
from app.models.orders import (
    PurchaseOrder,
    PurchaseOrderLine,
    Quotation,
    QuotationLine,
    Requirement,
    SalesOrder,
    SalesOrderLine,
)
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.archive import Dependents
from app.repositories.company import ApprovalLimitSettingsRepository, PaymentTermRepository
from app.repositories.entity import LegalEntityRepository, LocationRepository
from app.repositories.identity import TenantRepository
from app.repositories.orders import (
    GroupStat,
    ListFilters,
    OrderLookupRepository,
    PartyRef,
    PurchaseOrderLineRepository,
    PurchaseOrderRepository,
    QuotationLineRepository,
    QuotationRepository,
    RequirementLineRepository,
    RequirementRepository,
    SalesOrderLineRepository,
    SalesOrderRepository,
)
from app.repositories.reliability import TimerRepository
from app.repositories.sales import SalesRepositories
from app.schemas.compose import GeneratedDocumentRead, GenerateRequest
from app.schemas.orders import (
    Board,
    CurrencyTotal,
    Group,
    PurchaseOrderDetail,
    PurchaseOrderLineRead,
    PurchaseOrderRead,
    PurchaseOrderRef,
    QuotationDetail,
    QuotationLineRead,
    QuotationRead,
    QuotationRevision,
    SalesOrderDetail,
    SalesOrderLineRead,
    SalesOrderRead,
)
from app.schemas.sales import (
    GeneratedDocumentRef,
    MarginApprovalRead,
    QuotationResponseLineRead,
    QuotationResponseRead,
)
from app.services.entity_support import resolve_entity
from app.services.numbering_service import NumberingService
from app.services.order_states import (
    REQUIREMENT_TRANSITIONS,
    SALES_ORDER_TRANSITIONS,
    can_transition,
    ensure_transition,
    label,
)
from app.services.payment_term_service import PaymentTermSnapshots
from app.services.pricing import (
    DEFAULT_COVER_PCT,
    IncompletePricingError,
    LineInput,
    PricingError,
    QuoteInput,
    advance_amount,
    price,
    price_line,
    round_money,
)
from app.services.record_support import ensure_no_dependents
from app.validators.incoterms import validate_incoterm

DEFAULT_VALIDITY_DAYS = 30
BOARD_PER_GROUP = 20
QUOTATION_EXPIRE_TIMER = "quotation.expire"

type PricedHeader = Quotation | SalesOrder | PurchaseOrder
type PricedLine = QuotationLine | SalesOrderLine | PurchaseOrderLine


@dataclass(frozen=True)
class OrderRepositories:
    requirements: RequirementRepository
    requirement_lines: RequirementLineRepository
    quotations: QuotationRepository
    quotation_lines: QuotationLineRepository
    sales_orders: SalesOrderRepository
    sales_order_lines: SalesOrderLineRepository
    purchase_orders: PurchaseOrderRepository
    purchase_order_lines: PurchaseOrderLineRepository
    lookups: OrderLookupRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    timers: TimerRepository
    # Payment terms catalogue (ADR 0078); None where no transaction takes terms.
    payment_terms: PaymentTermRepository | None = None
    # Cost sheets, responses, versions, cancellations and the cross-module reads of C1 (ADRs
    # 0086-0089); None for callers that only run the M8 paths (timers, intake).
    sales: SalesRepositories | None = None
    # Legal entities and their locations (ADR 0130); None where the caller doesn't choose them.
    entities: LegalEntityRepository | None = None
    locations: LocationRepository | None = None


@dataclass(frozen=True)
class Actor:
    """Who is calling, for decisions that depend on the person and their role (ADR 0087)."""

    role: Role
    membership_id: uuid.UUID | None
    permissions: frozenset[Permission]


class DocumentDrafter(Protocol):
    """The document engine (compose, ADR 0052): a PI, quotation or PO is a generated document."""

    async def generate(self, req: GenerateRequest) -> GeneratedDocumentRead: ...


@dataclass(frozen=True)
class MarginGate:
    """Whether a quotation's margin may leave the company (QUO-07, ADR 0087)."""

    floor_pct: Decimal | None
    below_floor: bool
    # Below the floor and not covered by an approval of at least this margin.
    required: bool


def margin_gate(q: Quotation, floor_pct: Decimal | None) -> MarginGate:
    margin = q.margin_pct
    below = floor_pct is not None and margin is not None and margin < floor_pct
    approved = (
        q.margin_approval_status == MarginApprovalStatus.APPROVED.value
        and q.margin_approval_pct is not None
        and margin is not None
        and margin >= q.margin_approval_pct
    )
    return MarginGate(floor_pct, below, below and not approved)


class _HasLineInputs(Protocol):
    description: str
    quantity: Decimal
    unit: str
    unit_price: Decimal | None
    discount_pct: Decimal
    packing: str | None
    currency: str | None


def today() -> date:
    return clock.now().date()


def end_of_day(day: date) -> datetime:
    """Start of the next day in UTC: a quotation valid until 5 Dec is valid all of 5 Dec."""
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=clock.now().tzinfo)


def missing_text(missing: Iterable[str]) -> str:
    parts = []
    for item in missing:
        if item.startswith("price:"):
            parts.append(copy.ORDERS["missing_price"].format(n=item.split(":", 1)[1]))
        else:
            parts.append(copy.ORDERS.get(f"missing_{item}", item))
    return ", ".join(parts)


def costs_hidden_error() -> PermissionDeniedError:
    return PermissionDeniedError(
        copy.PLATFORM_ACCESS["cost_write_hidden"], details={"code": "costs_hidden"}
    )


def pricing_error(exc: PricingError) -> UnprocessableError:
    return UnprocessableError(exc.message, details={"code": exc.code})


def legacy_policy(costs_visible: bool) -> AccessPolicy:
    """The field policy of a caller described only by "may see costs" (timers, intake, tests):
    everything or none of cost, margin and supplier (ADR 0025)."""
    hidden = (
        frozenset()
        if costs_visible
        else frozenset(
            {
                HiddenField(FieldClass.COST),
                HiddenField(FieldClass.MARGIN),
                HiddenField(FieldClass.SUPPLIER),
            }
        )
    )
    return AccessPolicy(frozenset(Permission), hidden)


class OrderBase:
    """Common behaviour of the four commercial services.

    What a caller sees of costs, margins and suppliers is decided per resource by the caller's
    field policy (`field_visible`, ADR 0145); `costs_visible` alone describes callers without one.
    """

    def __init__(
        self,
        ctx: TenantContext,
        repos: OrderRepositories,
        numbering: NumberingService,
        *,
        costs_visible: bool,
        drafter: DocumentDrafter | None = None,
        policy: AccessPolicy | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self._policy = policy if policy is not None else legacy_policy(costs_visible)
        self._costs_visible = costs_visible if policy is None else self._sees(FieldClass.COST)
        # The document engine: issuing a PI drafts its document (ADR 0089).
        self._drafter = drafter

    # The resource this service mainly reads (quotation, sales order, purchase order...).
    RESOURCE: SensitiveResource = SensitiveResource.QUOTATION

    def _sees(self, field_class: FieldClass, resource: SensitiveResource | None = None) -> bool:
        return field_visible(self._policy, field_class, resource or self.RESOURCE)

    def _hidden_classes(self, resource: SensitiveResource) -> list[FieldClass]:
        return [
            c
            for c in (FieldClass.COST, FieldClass.MARGIN, FieldClass.SUPPLIER)
            if not self._sees(c, resource)
        ]

    def _ensure_may_write_costs(
        self, resource: SensitiveResource, lines: Iterable[Any] | None
    ) -> None:
        """Nobody enters what they can't see: costs or suppliers on lines are refused for a
        caller whose policy hides them (ADR 0145)."""
        for ln in lines or ():
            if getattr(ln, "unit_cost", None) is not None and not self._sees(
                FieldClass.COST, resource
            ):
                raise costs_hidden_error()
            if getattr(ln, "supplier_id", None) is not None and not self._sees(
                FieldClass.SUPPLIER, resource
            ):
                raise costs_hidden_error()

    def _ensure_purchase_orders_writable(self) -> None:
        """A purchase order is all costs and a supplier: writing one needs to see both."""
        resource = SensitiveResource.PURCHASE_ORDER
        if not (
            self._sees(FieldClass.COST, resource) and self._sees(FieldClass.SUPPLIER, resource)
        ):
            raise costs_hidden_error()

    def _ensure_lines_replaceable(
        self, resource: SensitiveResource, existing: Iterable[Any]
    ) -> None:
        """Replacing the lines of a record that holds costs or suppliers the caller can't see
        would erase them: refused (409) so a person who sees them makes the change."""
        cost_hidden = not self._sees(FieldClass.COST, resource)
        supplier_hidden = not self._sees(FieldClass.SUPPLIER, resource)
        for ln in existing:
            if (cost_hidden and getattr(ln, "unit_cost", None) is not None) or (
                supplier_hidden and getattr(ln, "supplier_id", None) is not None
            ):
                raise ConflictError(
                    copy.PLATFORM_ACCESS["hidden_costs_would_be_lost"],
                    details={"code": "hidden_fields_would_be_lost"},
                )

    # ------------------------------------------------------------ audit + events

    async def _entity_for(self, entity_id: uuid.UUID | None) -> uuid.UUID | None:
        """The legal entity of a new record when the caller names one (validated) or none was
        derived from a parent: the caller's chosen entity, else the default (ADR 0130)."""
        if self._r.entities is None:
            return entity_id
        return await resolve_entity(self._r.entities, entity_id)

    async def _check_locations(
        self, entity_id: uuid.UUID | None, *location_ids: uuid.UUID | None
    ) -> None:
        """Locations on an order must be live and belong to the order's entity (422)."""
        if self._r.locations is None:
            return
        for location_id in location_ids:
            if location_id is None:
                continue
            location = await self._r.locations.get_live(location_id)
            if location is None or (entity_id is not None and location.entity_id != entity_id):
                raise UnprocessableError(
                    copy.LOCATIONS["invalid"],
                    details={"code": "location_invalid", "location_id": str(location_id)},
                )

    async def _log(
        self,
        *,
        action: str,
        subject_type: str,
        subject_id: uuid.UUID,
        summary: str,
        event: str,
        payload: dict[str, Any] | None = None,
        changes: dict[str, Any] | None = None,
    ) -> None:
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=subject_type,
            subject_id=subject_id,
            summary=summary,
            changes=changes,
        )
        await self._r.events.append(
            self._ctx,
            type=event,
            subject_type=subject_type,
            subject_id=subject_id,
            payload=payload,
        )

    def _touch(self, obj: Requirement | PricedHeader) -> None:
        obj.version += 1
        obj.updated_by = self._ctx.actor_id

    @property
    def _sales(self) -> SalesRepositories:
        if self._r.sales is None:  # pragma: no cover - wiring error
            raise RuntimeError("the sales repositories are not wired for this service")
        return self._r.sales

    # ------------------------------------------------------------ archive (ADR 0089)

    @staticmethod
    def _ensure_live(obj: Requirement | PricedHeader) -> None:
        """Archived records are read-only (ADR 0074 amendment 1)."""
        if obj.archived_at is not None:
            raise ConflictError(
                copy.RECORDS["subject_archived"], details={"code": "subject_archived"}
            )

    async def _archive_record(
        self,
        obj: Requirement | PricedHeader,
        *,
        subject_type: str,
        kind: str,
        draft: bool,
        refused: str,
        dependents: Sequence[Dependents],
        expected_version: int | None,
    ) -> None:
        """Archive a draft: 409 when archived already, further along than a draft or still used,
        then the `If-Match` version (412/428), last so a refusal leaks nothing about versions."""
        self._ensure_live(obj)
        if not draft:
            raise ConflictError(refused, details={"code": "not_a_draft", "status": obj.status})
        ensure_no_dependents(dependents)
        ensure_version(
            expected_version if expected_version is not None else parse_if_match(None),
            obj.version,
        )
        obj.archived_at = clock.now()
        self._touch(obj)
        await self._cancel_timers(subject_type, obj.id)
        await self._log(
            action=AuditAction.ARCHIVE,
            subject_type=subject_type,
            subject_id=obj.id,
            summary=f"Archived {kind} {obj.ref}",
            event=f"{subject_type}.archived",
            payload={"ref": obj.ref},
            changes={"archived_at": {"from": None, "to": obj.archived_at.isoformat()}},
        )

    async def _restore_record(
        self, obj: Requirement | PricedHeader, *, subject_type: str, kind: str
    ) -> None:
        """Bring an archived draft back (owners and admins, `records:archived`, ADR 0089)."""
        if obj.archived_at is None:
            raise BadRequestError(copy.ARCHIVE["not_archived"])
        before = obj.archived_at.isoformat()
        obj.archived_at = None
        self._touch(obj)
        await self._log(
            action=AuditAction.RESTORE,
            subject_type=subject_type,
            subject_id=obj.id,
            summary=f"Restored {kind} {obj.ref}",
            event=f"{subject_type}.restored",
            payload={"ref": obj.ref},
            changes={"archived_at": {"from": before, "to": None}},
        )

    # ------------------------------------------------------------ proforma invoice (PI-01)

    async def _issue_proforma(self, so: SalesOrder, *, pi_date: date | None) -> None:
        """The one way a PI is issued (the issue-proforma action, and accepting a quotation with
        `issue_pi`): checks, the PI number, the status, audit and event, then the PI document
        drafted through compose in the same transaction (ADR 0024 §4, ADR 0089)."""
        if so.pi_number is not None:
            raise ConflictError(copy.ORDERS["pi_already_issued"].format(number=so.pi_number))
        current = SalesOrderStatus(so.status)
        ensure_transition(
            "sales order", SALES_ORDER_TRANSITIONS, current, SalesOrderStatus.PI_ISSUED
        )
        if so.pricing_status != PricingStatus.COMPLETE.value:
            raise ConflictError(
                copy.ORDERS["pi_needs_lines"],
                details={"missing": so.pricing_missing, "text": missing_text(so.pricing_missing)},
            )
        self._ensure_named_place(so.incoterm, so.incoterm_place)
        so.pi_number = await self._numbering.next("proforma", entity_id=so.entity_id)
        so.pi_date = pi_date or today()
        so.status = SalesOrderStatus.PI_ISSUED.value
        self._touch(so)
        await self._log(
            action=AuditAction.UPDATE,
            subject_type="sales_order",
            subject_id=so.id,
            summary=f"Issued proforma invoice {so.pi_number}",
            event="sales_order.pi_issued",
            payload={"ref": so.ref, "pi_number": so.pi_number},
            changes={
                "status": {"from": current.value, "to": so.status},
                "pi_number": {"from": None, "to": so.pi_number},
            },
        )
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        await self._draft_proforma(so)

    async def _draft_proforma(self, so: SalesOrder) -> None:
        """Draft (or re-draft, after an amendment) the order's PI document."""
        if self._drafter is None or so.pi_number is None:
            return
        await self._drafter.generate(
            GenerateRequest(type=ComposeDocType.PI, sales_order_id=so.id, doc_date=so.pi_date)
        )

    # ------------------------------------------------------------ generated documents

    async def _doc_ref(
        self,
        doc_type: ComposeDocType,
        *,
        sales_order_id: uuid.UUID | None = None,
        quotation_id: uuid.UUID | None = None,
        purchase_order_id: uuid.UUID | None = None,
    ) -> GeneratedDocumentRef | None:
        if self._r.sales is None:
            return None
        gen = await self._sales.queries.latest_generated(
            doc_type.value,
            sales_order_id=sales_order_id,
            quotation_id=quotation_id,
            purchase_order_id=purchase_order_id,
        )
        return await self._generated_ref(gen) if gen is not None else None

    async def _generated_ref(self, gen: GeneratedDocument) -> GeneratedDocumentRef:
        versions = await self._sales.queries.document_versions([gen.document_id])
        return GeneratedDocumentRef(
            generated_document_id=gen.id,
            document_id=gen.document_id,
            document_type_code=ComposeDocType(gen.document_type_code),
            doc_number=gen.doc_number,
            document_version=versions.get(gen.document_id, 1),
            status=GeneratedStatus(gen.status),
            created_at=gen.created_at,
        )

    # ------------------------------------------------------------ margin floor (ADR 0087)

    async def _margin_floor(self) -> Decimal | None:
        limits = await ApprovalLimitSettingsRepository(self._r.quotations.db).current()
        return limits.margin_floor_pct if limits is not None else None

    async def _ensure_margin_cleared(self, q: Quotation) -> None:
        """A quotation below the margin floor can't be sent or accepted until approved."""
        gate = margin_gate(q, await self._margin_floor())
        if not gate.required:
            return
        assert q.margin_pct is not None
        assert gate.floor_pct is not None
        if not self._sees(FieldClass.MARGIN, SensitiveResource.QUOTATION):
            raise ConflictError(
                copy.PLATFORM_ACCESS["below_margin_floor_hidden"],
                details={
                    "code": "below_margin_floor",
                    "approval_status": q.margin_approval_status,
                },
            )
        raise ConflictError(
            copy.SALES["below_margin_floor"].format(
                margin=format(q.margin_pct.normalize(), "f"),
                floor=format(gate.floor_pct.normalize(), "f"),
            ),
            details={
                "code": "below_margin_floor",
                "margin_pct": format(q.margin_pct, "f"),
                "floor_pct": format(gate.floor_pct, "f"),
                "approval_status": q.margin_approval_status,
            },
        )

    def _margin_approval_read(self, q: Quotation, gate: MarginGate) -> MarginApprovalRead:
        status = (
            MarginApprovalStatus(q.margin_approval_status) if q.margin_approval_status else None
        )
        visible = self._sees(FieldClass.MARGIN, SensitiveResource.QUOTATION)
        return MarginApprovalRead(
            status=status,
            label=copy.MARGIN_APPROVAL_LABELS.get(status.value) if status else None,
            approved_margin_pct=q.margin_approval_pct if visible else None,
            note=q.margin_approval_note,
            by=q.margin_approval_by,
            at=q.margin_approval_at,
            floor_pct=gate.floor_pct if visible else None,
            below_floor=gate.below_floor,
            required=gate.required,
        )

    def _reset_stale_approval(self, q: Quotation) -> dict[str, Any]:
        """An approval covers the margin it approved; a lower margin needs a new one."""
        if (
            q.margin_approval_status == MarginApprovalStatus.APPROVED.value
            and q.margin_approval_pct is not None
            and (q.margin_pct is None or q.margin_pct < q.margin_approval_pct)
        ):
            q.margin_approval_status = None
            q.margin_approval_pct = None
            q.margin_approval_note = None
            q.margin_approval_by = None
            q.margin_approval_at = None
            return {"margin_approval_status": {"from": "approved", "to": None}}
        return {}

    # ------------------------------------------------------------ master data

    async def _payment_term(
        self, values: dict[str, Any], *, customer_id: uuid.UUID | None, default_from_party: bool
    ) -> None:
        """Snapshot the payment term a quotation or order points at (ADR 0078). On create, a
        customer's default term applies when the person set neither a term nor wording."""
        terms = self._r.payment_terms
        if terms is None:
            return
        if (
            default_from_party
            and customer_id is not None
            and values.get("payment_term_id") is None
            and not values.get("payment_terms")
        ):
            default = await terms.default_for_party(customer_id)
            if default is not None:
                values["payment_term_id"] = default
        await PaymentTermSnapshots(terms).apply(values)

    async def _party(self, party_id: uuid.UUID, role: PartyRole) -> PartyRef:
        found = (await self._r.lookups.parties([party_id])).get(party_id)
        key = "customer" if role is PartyRole.CUSTOMER else "supplier"
        if found is None:
            raise UnprocessableError(
                copy.ORDERS[f"{key}_not_found"], details={"code": f"{key}_not_found"}
            )
        if role.value not in found.roles:
            raise UnprocessableError(
                copy.ORDERS[f"not_a_{key}"].format(name=found.name),
                details={"code": f"not_a_{key}"},
            )
        return found

    async def _suppliers(self, ids: Iterable[uuid.UUID | None]) -> None:
        for sid in {i for i in ids if i is not None}:
            await self._party(sid, PartyRole.SUPPLIER)

    async def _products(self, ids: Iterable[uuid.UUID | None]) -> None:
        wanted = {i for i in ids if i is not None}
        if wanted and await self._r.lookups.live_products(list(wanted)) != wanted:
            raise UnprocessableError(
                copy.ORDERS["product_not_found"], details={"code": "product_not_found"}
            )

    async def _names(self, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
        refs = await self._r.lookups.parties([i for i in ids if i is not None])
        return {k: v.name for k, v in refs.items()}

    async def _base_currency(self) -> str:
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        return tenant.base_currency if tenant is not None else "USD"

    # ------------------------------------------------------------ pricing

    def _reprice(self, header: PricedHeader, lines: Sequence[PricedLine]) -> None:
        """Recompute every stored amount from the inputs. Raises 422 on inconsistent input; an
        incomplete draft is stored with empty totals and the list of what's missing."""
        currency = header.currency
        incoterm = IncotermCode(header.incoterm) if header.incoterm else None
        inputs = [
            LineInput(
                quantity=ln.quantity,
                unit_price=ln.unit_price,
                discount_pct=ln.discount_pct,
                unit_cost=getattr(ln, "unit_cost", None),
            )
            for ln in lines
        ]
        quote = QuoteInput(
            currency=currency,
            incoterm=incoterm,
            lines=inputs,
            freight=header.freight_amount,
            insurance=header.insurance_amount,
            insurance_rate_pct=header.insurance_rate_pct,
            insurance_cover_pct=header.insurance_cover_pct,
            discount_pct=header.discount_pct,
            discount_amount=header.discount_amount,
        )
        try:
            result = price(quote)
        except IncompletePricingError as exc:
            for ln, inp in zip(lines, inputs, strict=True):
                try:
                    one = price_line(inp, currency)
                except PricingError as err:
                    raise pricing_error(err) from err
                ln.line_amount = one.gross if one else None
                ln.line_discount = one.discount if one else None
                ln.line_total = one.net if one else None
            header.pricing_status = PricingStatus.INCOMPLETE.value
            header.pricing_missing = list(exc.missing)
            for name in (
                "subtotal_amount",
                "discount_total",
                "goods_amount",
                "insurance_total",
                "total_amount",
                "cost_total",
                "margin_amount",
                "margin_pct",
            ):
                setattr(header, name, None)
            return
        except PricingError as exc:
            raise pricing_error(exc) from exc
        for ln, res in zip(lines, result.lines, strict=True):
            ln.line_amount, ln.line_discount, ln.line_total = res.gross, res.discount, res.net
        header.pricing_status = PricingStatus.COMPLETE.value
        header.pricing_missing = []
        header.subtotal_amount = result.subtotal
        header.discount_total = result.discount
        header.goods_amount = result.goods_value
        header.insurance_total = result.insurance
        header.total_amount = result.total
        header.cost_total = result.cost_total
        header.margin_amount = result.margin
        header.margin_pct = result.margin_pct

    @staticmethod
    def _check_line_currency(currency: str, lines: Sequence[_HasLineInputs]) -> None:
        for ln in lines:
            if ln.currency is not None and ln.currency != currency:
                raise pricing_error(
                    PricingError("currency_mismatch", currency=ln.currency, expected=currency)
                )

    # ------------------------------------------------------------ reads (with redaction)

    def _redact_header[T: BaseModel](self, read: T, resource: SensitiveResource) -> T:
        update: dict[str, Any] = {
            "costs_visible": self._sees(FieldClass.COST, resource),
            "hidden_fields": self._hidden_classes(resource),
        }
        if not self._sees(FieldClass.COST, resource):
            update["cost_total"] = None
        if not self._sees(FieldClass.MARGIN, resource):
            update |= {"margin_amount": None, "margin_pct": None}
        return read.model_copy(update=update)

    def _redact_line[T: BaseModel](self, read: T, resource: SensitiveResource) -> T:
        update: dict[str, Any] = {}
        if not self._sees(FieldClass.COST, resource):
            update |= {"unit_cost": None, "cost_source": None, "cost_source_ref": None}
        if not self._sees(FieldClass.SUPPLIER, resource):
            update["supplier_id"] = None
        return read.model_copy(update=update) if update else read

    def quotation_read(self, q: Quotation, names: dict[uuid.UUID, str]) -> QuotationRead:
        read = QuotationRead.model_validate(q).model_copy(
            update={"customer_name": names.get(q.customer_id)}
        )
        return self._redact_header(read, SensitiveResource.QUOTATION)

    async def quotation_detail(self, q: Quotation) -> QuotationDetail:
        names = await self._names([q.customer_id])
        lines = await self._r.quotation_lines.for_parent(q.id)
        revisions = await self._r.quotations.revisions(q.ref)
        so = await self._r.sales_orders.by_quotation(q.id)
        margin = None
        responses: list[QuotationResponseRead] = []
        if self._r.sales is not None:
            margin = self._margin_approval_read(q, margin_gate(q, await self._margin_floor()))
            responses = await self._responses(q.id)
        return QuotationDetail(
            **self.quotation_read(q, names).model_dump(),
            lines=[
                self._redact_line(QuotationLineRead.model_validate(ln), SensitiveResource.QUOTATION)
                for ln in lines
            ],
            revisions=[
                QuotationRevision.model_validate(r) for r in revisions if r.archived_at is None
            ],
            sales_order_id=so.id if so else None,
            margin_approval=margin,
            responses=responses,
            document=await self._doc_ref(ComposeDocType.QUOTATION, quotation_id=q.id),
        )

    async def _responses(self, quotation_id: uuid.UUID) -> list[QuotationResponseRead]:
        rows = await self._sales.responses.for_quotation(quotation_id)
        lines = await self._sales.response_lines.for_responses([r.id for r in rows])
        return [
            QuotationResponseRead(
                id=r.id,
                quotation_id=r.quotation_id,
                outcome=r.outcome,
                outcome_label=copy.RESPONSE_LABELS.get(r.outcome, r.outcome),
                channel=r.channel,
                received_at=r.received_at,
                note=r.note,
                lines=[
                    QuotationResponseLineRead(
                        line_id=ln.quotation_line_id,
                        line_no=ln.line_no,
                        decision=ln.decision,
                        decision_label=copy.RESPONSE_LABELS.get(ln.decision, ln.decision),
                        counter_unit_price=ln.counter_unit_price,
                        counter_quantity=ln.counter_quantity,
                        note=ln.note,
                    )
                    for ln in lines.get(r.id, [])
                ],
                created_at=r.created_at,
                created_by=r.created_by,
            )
            for r in rows
        ]

    def sales_order_read(self, so: SalesOrder, names: dict[uuid.UUID, str]) -> SalesOrderRead:
        balance = (
            so.total_amount - so.advance_amount
            if so.total_amount is not None and so.advance_amount is not None
            else None
        )
        read = SalesOrderRead.model_validate(so).model_copy(
            update={"customer_name": names.get(so.customer_id), "balance_amount": balance}
        )
        return self._redact_header(read, SensitiveResource.SALES_ORDER)

    async def sales_order_detail(self, so: SalesOrder) -> SalesOrderDetail:
        names = await self._names([so.customer_id])
        lines = await self._r.sales_order_lines.for_parent(so.id)
        pos, _ = await self._r.purchase_orders.search(
            ListFilters(sales_order_id=so.id), cursor=None, limit=200
        )
        refs = [PurchaseOrderRef.model_validate(p) for p in pos]
        if not self._sees(FieldClass.SUPPLIER, SensitiveResource.SALES_ORDER):
            refs = [r.model_copy(update={"supplier_id": None}) for r in refs]
        return SalesOrderDetail(
            **self.sales_order_read(so, names).model_dump(),
            lines=[
                self._redact_line(
                    SalesOrderLineRead.model_validate(ln), SensitiveResource.SALES_ORDER
                )
                for ln in lines
            ],
            purchase_orders=refs,
            ordered_line_ids=(
                sorted(
                    await self._r.purchase_order_lines.ordered_sales_lines([ln.id for ln in lines])
                )
                if self._sees(FieldClass.SUPPLIER, SensitiveResource.SALES_ORDER)
                else None
            ),
            proforma_document=await self._doc_ref(ComposeDocType.PI, sales_order_id=so.id),
        )

    def purchase_order_read(
        self, po: PurchaseOrder, names: dict[uuid.UUID, str]
    ) -> PurchaseOrderRead:
        resource = SensitiveResource.PURCHASE_ORDER
        update: dict[str, Any] = {
            "supplier_name": names.get(po.supplier_id),
            "costs_visible": self._sees(FieldClass.COST, resource),
            "hidden_fields": self._hidden_classes(resource),
        }
        if not self._sees(FieldClass.COST, resource):
            # A purchase order's prices are our costs: hide every amount (ADR 0025).
            update |= dict.fromkeys(PO_AMOUNTS)
        if not self._sees(FieldClass.SUPPLIER, resource):
            update |= {"supplier_name": None, "supplier_id": None}
        return PurchaseOrderRead.model_validate(po).model_copy(update=update)

    async def purchase_order_detail(self, po: PurchaseOrder) -> PurchaseOrderDetail:
        names = await self._names([po.supplier_id])
        rows = await self._r.purchase_order_lines.for_parent(po.id)
        lines = [
            PurchaseOrderLineRead.model_validate(ln).model_copy(
                update={"balance_qty": max(ln.quantity - ln.accepted_qty, Decimal(0))}
            )
            for ln in rows
        ]
        if not self._sees(FieldClass.COST, SensitiveResource.PURCHASE_ORDER):
            lines = [ln.model_copy(update=dict.fromkeys(PO_LINE_AMOUNTS)) for ln in lines]
        return PurchaseOrderDetail(
            **self.purchase_order_read(po, names).model_dump(),
            lines=lines,
            document=await self._doc_ref(ComposeDocType.SUPPLIER_PO, purchase_order_id=po.id),
            receipt_status=receipt_status(rows),
        )

    # ------------------------------------------------------------ boards

    async def _board[M: Requirement | PricedHeader, T](
        self,
        *,
        stats: Sequence[GroupStat],
        heads: Sequence[tuple[M, int]],
        group_by: str,
        statuses: Sequence[StrEnum],
        show_empty: bool,
        per_group: int,
        empty_label: str,
        totals_visible: bool,
        to_reads: Callable[[list[M]], Awaitable[list[T]]],
    ) -> Board[T]:
        def key_of(value: object) -> str:
            return "none" if value is None else str(value)

        counts: dict[str, int] = {}
        sums: dict[str, dict[str, Decimal]] = {}
        for s in stats:
            k = key_of(s.key)
            counts[k] = counts.get(k, 0) + s.count
            if s.currency is not None and s.amount is not None:
                bucket = sums.setdefault(k, {})
                bucket[s.currency] = bucket.get(s.currency, Decimal(0)) + s.amount

        rows: dict[str, list[tuple[M, int]]] = {}
        for obj, rn in heads:
            value = obj.status if group_by == "stage" else _party_of(obj)
            rows.setdefault(key_of(value), []).append((obj, rn))

        if group_by == "stage":
            keys = [s.value for s in statuses if show_empty or s.value in counts]
            labels = {k: label(k) for k in keys}
        else:
            ids = [uuid.UUID(k) for k in counts if k != "none"]
            names = await self._names(ids)
            labels = {str(i): names.get(i, empty_label) for i in ids}
            if "none" in counts:
                labels["none"] = empty_label
            keys = sorted(labels, key=lambda k: (k == "none", labels[k].casefold(), k))

        all_objs = [obj for k in keys for obj, rn in rows.get(k, []) if rn <= per_group]
        reads = await to_reads(all_objs)
        by_obj = dict(zip((id(o) for o in all_objs), reads, strict=True))
        groups: list[Group[T]] = []
        for k in keys:
            members = rows.get(k, [])
            shown = [obj for obj, rn in members if rn <= per_group]
            more = any(rn > per_group for _, rn in members)
            next_cursor = encode_cursor((shown[-1].created_at, shown[-1].id)) if more else None
            totals = (
                [CurrencyTotal(currency=c, amount=a) for c, a in sorted(sums.get(k, {}).items())]
                if totals_visible
                else []
            )
            groups.append(
                Group(
                    key=k,
                    label=labels[k],
                    count=counts.get(k, 0),
                    totals=totals,
                    items=[by_obj[id(o)] for o in shown],
                    next_cursor=next_cursor,
                )
            )
        return Board(group_by=group_by, groups=groups)

    # ------------------------------------------------------------ builders

    async def _expire_timer(self, q: Quotation) -> None:
        if q.valid_until is None:
            return
        await self._r.timers.schedule(
            tenant_id=self._ctx.tenant_id,
            kind=QUOTATION_EXPIRE_TIMER,
            subject_type="quotation",
            subject_id=q.id,
            due_at=end_of_day(q.valid_until),
            payload={"ref": q.ref, "revision": q.revision},
            dedupe_key=f"{QUOTATION_EXPIRE_TIMER}:{q.id}",
        )

    async def _cancel_timers(self, subject_type: str, subject_id: uuid.UUID) -> None:
        await self._r.timers.cancel_for_subject(subject_type, subject_id)

    @staticmethod
    def _ensure_named_place(incoterm: str | None, place: str | None) -> None:
        """Before a price leaves the company (quotation sent, PI issued) its Incoterm needs a
        named place (Incoterms 2020; shared rule in app/validators/incoterms.py)."""
        if incoterm is None:
            return
        errors = validate_incoterm(incoterm, place).errors
        if errors:
            raise ConflictError(errors[0].message, details={"code": errors[0].code.value})

    def _ensure_not_terminal(self, kind: str, status: str, allowed: frozenset[str]) -> None:
        if status not in allowed:
            raise ConflictError(
                copy.ORDERS["not_editable"].format(kind=kind, status=label(status).lower()),
                details={"status": status},
            )

    async def _advance_requirement(
        self, requirement_id: uuid.UUID | None, target: RequirementStatus, *, why: str
    ) -> None:
        """Move the linked requirement along when its table allows it; otherwise leave it."""
        if requirement_id is None:
            return
        requirement = await self._r.requirements.get_one(requirement_id, lock=True)
        if requirement is None:
            return
        current = RequirementStatus(requirement.status)
        if not can_transition(REQUIREMENT_TRANSITIONS, current, target):
            return
        requirement.status = target.value
        self._touch(requirement)
        await self._log(
            action=AuditAction.UPDATE,
            subject_type="requirement",
            subject_id=requirement.id,
            summary=f"Requirement {requirement.ref}: {current.value} → {target.value} ({why})",
            event="requirement.status_changed",
            payload={"from": current.value, "to": target.value, "reason": why},
            changes={"status": {"from": current.value, "to": target.value}},
        )

    def _apply_advance(
        self, so: SalesOrder, *, pct: Decimal | None, amount: Decimal | None
    ) -> None:
        """Advance on the proforma: a percentage of the total, or a fixed amount up to it."""
        so.advance_pct, so.advance_amount = pct, amount
        if pct is not None:
            so.advance_amount = (
                advance_amount(so.total_amount, pct, so.currency)
                if so.total_amount is not None
                else None
            )
        elif amount is not None:
            if round_money(amount, so.currency) != amount:
                raise pricing_error(PricingError("too_precise", currency=so.currency))
            if so.total_amount is not None and amount > so.total_amount:
                raise UnprocessableError(
                    copy.ORDERS["advance_too_large"], details={"code": "advance_too_large"}
                )

    def _price_new(self, header: PricedHeader, lines: Sequence[PricedLine]) -> None:
        """Price unsaved rows BEFORE the insert, so inconsistent input is a 422 from pricing rather
        than a CHECK violation. Column defaults only apply at insert, so set them here."""
        if header.insurance_cover_pct is None:
            header.insurance_cover_pct = DEFAULT_COVER_PCT
        header.pricing_missing = []
        for ln in lines:
            if ln.discount_pct is None:
                ln.discount_pct = Decimal(0)
        self._reprice(header, lines)

    async def _insert_purchase_order(
        self, po: PurchaseOrder, lines: Sequence[PurchaseOrderLine]
    ) -> tuple[PurchaseOrder, list[PurchaseOrderLine]]:
        po.tenant_id = self._ctx.tenant_id
        po.created_by = po.updated_by = self._ctx.actor_id
        self._price_new(po, lines)
        order = await self._r.purchase_orders.add(po)
        for ln in lines:
            ln.tenant_id = self._ctx.tenant_id
            ln.purchase_order_id = order.id
        saved = await self._r.purchase_order_lines.replace(order.id, lines)
        await self._r.purchase_orders.refresh(order)
        return order, saved

    async def _insert_quotation(
        self, q: Quotation, lines: Sequence[QuotationLine]
    ) -> tuple[Quotation, list[QuotationLine]]:
        """Persist a new quotation (any revision) with its lines, priced."""
        q.tenant_id = self._ctx.tenant_id
        q.created_by = q.updated_by = self._ctx.actor_id
        self._price_new(q, lines)
        quotation = await self._r.quotations.add(q)
        for ln in lines:
            ln.tenant_id = self._ctx.tenant_id
            ln.quotation_id = quotation.id
        saved = await self._r.quotation_lines.replace(quotation.id, lines)
        await self._r.quotations.refresh(quotation)
        return quotation, saved

    async def _insert_sales_order(
        self, so: SalesOrder, lines: Sequence[SalesOrderLine]
    ) -> tuple[SalesOrder, list[SalesOrderLine]]:
        so.tenant_id = self._ctx.tenant_id
        so.created_by = so.updated_by = self._ctx.actor_id
        self._price_new(so, lines)
        order = await self._r.sales_orders.add(so)
        for ln in lines:
            ln.tenant_id = self._ctx.tenant_id
            ln.sales_order_id = order.id
        saved = await self._r.sales_order_lines.replace(order.id, lines)
        await self._r.sales_orders.refresh(order)
        return order, saved

    async def _new_sales_order_from_quotation(
        self, q: Quotation, lines: Sequence[QuotationLine], *, status: str
    ) -> tuple[SalesOrder, list[SalesOrderLine]]:
        return await self._insert_sales_order(
            SalesOrder(
                ref=await self._numbering.next("sales_order", entity_id=q.entity_id),
                entity_id=q.entity_id,
                status=status,
                quotation_id=q.id,
                requirement_id=q.requirement_id,
                customer_id=q.customer_id,
                trade_direction=q.trade_direction,
                currency=q.currency,
                incoterm=q.incoterm,
                incoterm_place=q.incoterm_place,
                payment_terms=q.payment_terms,
                # The order keeps the quotation's snapshot: what the buyer accepted.
                payment_term_id=q.payment_term_id,
                payment_term_snapshot=q.payment_term_snapshot,
                freight_amount=q.freight_amount,
                insurance_amount=q.insurance_amount,
                insurance_rate_pct=q.insurance_rate_pct,
                insurance_cover_pct=q.insurance_cover_pct,
                discount_pct=q.discount_pct,
                discount_amount=q.discount_amount,
                notes=q.notes,
            ),
            [
                SalesOrderLine(
                    quotation_line_id=ln.id,
                    line_no=ln.line_no,
                    product_id=ln.product_id,
                    description=ln.description,
                    quantity=ln.quantity,
                    unit=ln.unit,
                    packing=ln.packing,
                    unit_price=ln.unit_price,
                    discount_pct=ln.discount_pct,
                    unit_cost=ln.unit_cost,
                    cost_source=ln.cost_source,
                    cost_source_ref=ln.cost_source_ref,
                    supplier_id=ln.supplier_id,
                )
                for ln in lines
            ],
        )


def receipt_status(lines: Sequence[PurchaseOrderLine]) -> ReceiptStatus:
    """How much of a purchase order has arrived in good condition (ADR 0139)."""
    if not any(ln.received_qty > 0 for ln in lines):
        return ReceiptStatus.NOT_RECEIVED
    if all(ln.accepted_qty >= ln.quantity for ln in lines):
        return ReceiptStatus.RECEIVED
    return ReceiptStatus.PARTIALLY_RECEIVED


def _party_of(obj: object) -> object:
    for attr in ("customer_id", "supplier_id"):
        if hasattr(obj, attr):
            return getattr(obj, attr)
    return None
