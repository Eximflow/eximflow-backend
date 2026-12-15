"""Sales orders and proforma invoices: create, edit, issue the PI number, move through the pipeline,
and raise purchase orders to suppliers (one per supplier) from the order's lines."""

from __future__ import annotations

import builtins
import re
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from app.core import clock, copy
from app.core.access_policy import (
    AccessPolicy,
    FieldClass,
    SensitiveResource,
    hidden_keys,
)
from app.core.constants import AuditAction, PartyRole, ProductCategory, Role, TradeDirection
from app.core.diff import changes_between
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.masters_constants import CreditDecision, CreditHoldStatus
from app.core.order_constants import (
    CostSource,
    OrderGroupBy,
    PricingStatus,
    PurchaseOrderStatus,
    SalesOrderStatus,
)
from app.core.rules_constants import PaymentMethod as RulePaymentMethod
from app.core.rules_constants import ProductFlag, TransportMode
from app.core.sales_constants import CancellationKind
from app.core.shipment_constants import OpsState, ShipmentStatus
from app.core.tenancy import TenantContext
from app.models.orders import PurchaseOrder, PurchaseOrderLine, SalesOrder, SalesOrderLine
from app.models.sales import SalesOrderLineCancellation, SalesOrderVersion
from app.repositories.orders import ListFilters
from app.repositories.party import PartyRepository
from app.repositories.party_document_requirement import PartyDocumentRequirementRepository
from app.repositories.records import MemberDirectory
from app.repositories.sales import DocumentFact, ShipmentLineFact
from app.rules.requirements import ShipmentFacts as RuleFacts
from app.schemas.credit import CreditApprovalRequest
from app.schemas.orders import (
    Board,
    ProformaIssue,
    PurchaseOrderSplit,
    PurchaseOrderSplitRequest,
    SalesOrderAmend,
    SalesOrderAmendLine,
    SalesOrderCreate,
    SalesOrderDetail,
    SalesOrderLineIn,
    SalesOrderLineRead,
    SalesOrderOpening,
    SalesOrderRead,
    SalesOrderTransition,
    SalesOrderUpdate,
    SkippedLine,
)
from app.schemas.pagination import Page
from app.schemas.sales import (
    Fulfilment,
    FulfilmentLine,
    FulfilmentShipment,
    LineCancellationRead,
    LineCancelRequest,
    OrderRequiredDocument,
    OrderRequirementFacts,
    OrderRequirements,
    SalesOrderVersionRead,
    SalesOrderVersions,
)
from app.services.confirm_guards import ConfirmGuard, OrderToConfirm
from app.services.credit_service import CreditService
from app.services.numbering_service import NumberingService
from app.services.order_states import (
    SALES_ORDER_OPEN,
    SALES_ORDER_PRICES_EDITABLE,
    SALES_ORDER_TRANSITIONS,
    ensure_transition,
)
from app.services.order_support import (
    BOARD_PER_GROUP,
    DocumentDrafter,
    OrderBase,
    OrderRepositories,
    missing_text,
    today,
)
from app.services.rule_pack_service import RulePackService
from app.services.shipments.requirements import buyer_pack
from app.validators.units import IncompatibleUnitsError, convert

SUBJECT = "sales_order"

# Fields that change what the buyer pays: only while the order is a draft (before its PI).
PRICE_FIELDS = frozenset(
    {
        "currency",
        "incoterm",
        "incoterm_place",
        "insurance_cover_pct",
        "freight_amount",
        "insurance_amount",
        "insurance_rate_pct",
        "discount_pct",
        "discount_amount",
        "payment_terms",
        "advance_pct",
        "advance_amount",
        "lines",
    }
)
# Sales order statuses from which suppliers may be ordered: the buyer has committed.
PURCHASABLE = frozenset({SalesOrderStatus.CONFIRMED, SalesOrderStatus.PARTIALLY_SHIPPED})
# An order changes through an amendment (with a reason) once it was agreed (ADR 0088).
AMENDABLE = frozenset(
    {
        SalesOrderStatus.DRAFT.value,
        SalesOrderStatus.PI_ISSUED.value,
        SalesOrderStatus.CONFIRMED.value,
        SalesOrderStatus.PARTIALLY_SHIPPED.value,
    }
)
# Lines are cancelled or short-closed on orders the buyer agreed (a draft is just edited).
CANCELLABLE = frozenset(
    {
        SalesOrderStatus.PI_ISSUED.value,
        SalesOrderStatus.CONFIRMED.value,
        SalesOrderStatus.PARTIALLY_SHIPPED.value,
        SalesOrderStatus.SHIPPED.value,
    }
)
# Cargo counts as shipped once it has sailed (left the origin port, ADR 0071).
SHIPPED_STATES = frozenset(
    {OpsState.SAILED.value, OpsState.ARRIVED.value, OpsState.DELIVERED.value}
)
# Line fields an amendment may change; cost fields are redacted for roles that can't see costs.
LINE_FIELDS = (
    "product_id",
    "description",
    "quantity",
    "unit",
    "packing",
    "unit_price",
    "discount_pct",
    "unit_cost",
    "supplier_id",
    "tax_rate_pct",  # --- #640 line tax rate (ADR 0745); not a cost key
)
COST_KEYS = frozenset(
    {
        "unit_cost",
        "cost_source",
        "cost_source_ref",
        "supplier_id",
        "cost_total",
        "margin_amount",
        "margin_pct",
    }
)
_PAYMENT = {"cad": RulePaymentMethod.DP}
UNKNOWN_COUNTRY = "ZZ"


def build_lines(
    data: builtins.list[SalesOrderLineIn],
    tenant_id: uuid.UUID,
    sales_order_id: uuid.UUID | None,
) -> builtins.list[SalesOrderLine]:
    return [
        SalesOrderLine(
            tenant_id=tenant_id,
            sales_order_id=sales_order_id,
            line_no=no,
            product_id=ln.product_id,
            description=ln.description,
            quantity=ln.quantity,
            unit=ln.unit,
            packing=ln.packing,
            unit_price=ln.unit_price,
            discount_pct=ln.discount_pct,
            unit_cost=ln.unit_cost,
            cost_source=CostSource.MANUAL.value if ln.unit_cost is not None else None,
            supplier_id=ln.supplier_id,
            tax_rate_pct=ln.tax_rate_pct,  # --- #640 line tax rate
        )
        for no, ln in enumerate(data, start=1)
    ]


def _redact(data: dict[str, Any], keys: frozenset[str] = COST_KEYS) -> dict[str, Any]:
    """Drop the hidden keys (`lines.3.unit_cost` style paths too) from a version's changes."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        leaf = key.rsplit(".", 1)[-1]
        if leaf in keys:
            continue
        if isinstance(value, dict):
            out[key] = _redact(value, keys)
        elif isinstance(value, list):
            out[key] = [_redact(v, keys) if isinstance(v, dict) else v for v in value]
        else:
            out[key] = value
    return out


class SalesOrderService(OrderBase):
    def __init__(
        self,
        ctx: TenantContext,
        repos: OrderRepositories,
        numbering: NumberingService,
        *,
        costs_visible: bool,
        drafter: DocumentDrafter | None = None,
        rule_packs: RulePackService | None = None,
        confirm_guards: Sequence[ConfirmGuard] = (),
        credit: CreditService | None = None,
        policy: AccessPolicy | None = None,
    ) -> None:
        super().__init__(
            ctx, repos, numbering, costs_visible=costs_visible, drafter=drafter, policy=policy
        )
        self._rule_packs = rule_packs
        # Checks that refuse a confirmation outright (409), run in order before the credit check:
        # the buyer PO's differences must be decided (ADR 0136); sanctions screening joins here.
        self._confirm_guards = tuple(confirm_guards)
        # The credit check at confirmation (ADR 0132); None where no person confirms orders.
        self._credit = credit

    RESOURCE = SensitiveResource.SALES_ORDER

    # ------------------------------------------------------------ reads

    async def list(
        self,
        *,
        statuses: builtins.list[SalesOrderStatus] | None = None,
        customer_id: uuid.UUID | None = None,
        q: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[SalesOrderRead]:
        filters = ListFilters(
            statuses=tuple(s.value for s in statuses) if statuses else None,
            party_id=customer_id,
            q=q,
        )
        rows, next_cursor = await self._r.sales_orders.search(filters, cursor=cursor, limit=limit)
        return Page(items=await self._reads(rows), next_cursor=next_cursor)

    async def board(
        self,
        *,
        group_by: OrderGroupBy,
        statuses: builtins.list[SalesOrderStatus] | None = None,
        customer_id: uuid.UUID | None = None,
        q: str | None = None,
        show_empty: bool = False,
        per_group: int = BOARD_PER_GROUP,
    ) -> Board[SalesOrderRead]:
        filters = ListFilters(
            statuses=tuple(s.value for s in statuses) if statuses else None,
            party_id=customer_id,
            q=q,
        )
        return await self._board(
            stats=await self._r.sales_orders.group_stats(filters, group_by.value),
            heads=await self._r.sales_orders.group_heads(filters, group_by.value, per_group),
            group_by=group_by.value,
            statuses=statuses or list(SalesOrderStatus),
            show_empty=show_empty,
            per_group=per_group,
            empty_label=copy.ORDERS["no_customer"],
            totals_visible=True,
            to_reads=self._reads,
        )

    async def get(self, sales_order_id: uuid.UUID) -> SalesOrderDetail:
        return await self.sales_order_detail(await self._require(sales_order_id))

    # ------------------------------------------------------------ writes

    async def create(self, data: SalesOrderCreate) -> SalesOrderDetail:
        self._ensure_may_write_costs(SensitiveResource.SALES_ORDER, data.lines)
        await self._party(data.customer_id, PartyRole.CUSTOMER)
        await self._products(ln.product_id for ln in data.lines)
        await self._suppliers(ln.supplier_id for ln in data.lines)
        self._check_line_currency(data.currency, data.lines)
        header = data.model_dump(exclude={"lines", "advance_pct", "advance_amount"})
        await self._payment_term(header, customer_id=data.customer_id, default_from_party=True)
        header["salesperson_user_id"] = await self._salesperson_for(data)  # --- #299
        header["entity_id"] = await self._entity_for(data.entity_id)
        await self._check_locations(
            header["entity_id"], data.ship_from_location_id, data.bill_from_location_id
        )
        draft = SalesOrder(
            ref=await self._numbering.next("sales_order", entity_id=header["entity_id"]),
            status=SalesOrderStatus.DRAFT.value,
            **header,
        )
        lines = build_lines(data.lines, self._ctx.tenant_id, None)
        # Price and check the advance on the unsaved rows, so bad input never reaches the DB.
        self._price_new(draft, lines)
        self._apply_advance(draft, pct=data.advance_pct, amount=data.advance_amount)
        so, _ = await self._insert_sales_order(draft, lines)
        await self._log(
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"Created sales order {so.ref}",
            event="sales_order.created",
            payload={"ref": so.ref},
        )
        return await self.sales_order_detail(so)

    async def open_balance(self, data: SalesOrderOpening) -> SalesOrderDetail:
        """An order agreed before the workspace started (an open-balance import, ADR 0114 §1).

        Created as on `create` (customer, products, prices, payment term snapshot), keeping the
        number and PI it already has (no PI document is drafted), with each line's quantity
        shipped before; then moved along the legal transitions: confirmed, and partially shipped
        when something shipped. Every step is audited like a person's."""
        order = data.order
        await self._party(order.customer_id, PartyRole.CUSTOMER)
        await self._products(ln.product_id for ln in order.lines)
        await self._suppliers(ln.supplier_id for ln in order.lines)
        self._check_line_currency(order.currency, order.lines)
        if await self._r.sales_orders.ref_taken(data.ref):
            raise ConflictError(
                copy.OPENING_BALANCES["order_number_taken"].format(number=data.ref),
                details={"code": "order_number_taken"},
            )
        if data.pi_number and await self._r.sales_orders.pi_number_taken(data.pi_number):
            raise ConflictError(
                copy.OPENING_BALANCES["pi_number_taken"].format(number=data.pi_number),
                details={"code": "pi_number_taken"},
            )
        header = order.model_dump(exclude={"lines", "advance_pct", "advance_amount"})
        await self._payment_term(header, customer_id=order.customer_id, default_from_party=True)
        header["salesperson_user_id"] = await self._salesperson_for(order)  # --- #299
        draft = SalesOrder(
            ref=data.ref,
            status=SalesOrderStatus.DRAFT.value,
            pi_number=data.pi_number,
            pi_date=data.pi_date if data.pi_number else None,
            **header,
        )
        lines = build_lines(order.lines, self._ctx.tenant_id, None)
        for line, shipped in zip(lines, data.shipped, strict=True):
            if shipped > line.quantity:
                raise UnprocessableError(
                    copy.OPENING_BALANCES["shipped_above_ordered"].format(line=line.line_no),
                    details={"code": "shipped_above_ordered", "line_no": line.line_no},
                )
            line.opening_shipped_qty = shipped
        if all(ln.opening_shipped_qty >= ln.quantity for ln in lines):
            raise ConflictError(
                copy.OPENING_BALANCES["order_not_open"].format(number=data.ref),
                details={"code": "order_not_open"},
            )
        self._price_new(draft, lines)
        self._apply_advance(draft, pct=order.advance_pct, amount=order.advance_amount)
        so, _ = await self._insert_sales_order(draft, lines)
        await self._log(
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"Created sales order {so.ref} as an opening balance",
            event="sales_order.created",
            payload={"ref": so.ref, "opening_balance": True},
            changes={
                f"lines.{ln.line_no}.opening_shipped_qty": {
                    "from": None,
                    "to": format(ln.opening_shipped_qty, "f"),
                }
                for ln in lines
                if ln.opening_shipped_qty > 0
            },
        )
        steps = [SalesOrderStatus.CONFIRMED]
        if any(ln.opening_shipped_qty > 0 for ln in lines):
            steps.append(SalesOrderStatus.PARTIALLY_SHIPPED)
        detail: SalesOrderDetail | None = None
        for step in steps:
            detail = await self.transition(
                so.id, SalesOrderTransition(to=step), expected_version=None
            )
        assert detail is not None
        return detail

    async def update(
        self, sales_order_id: uuid.UUID, data: SalesOrderUpdate, *, expected_version: int
    ) -> SalesOrderDetail:
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        ensure_version(expected_version, so.version)
        touched = set(data.model_fields_set)
        if touched & PRICE_FIELDS:
            self._ensure_not_terminal("sales order", so.status, SALES_ORDER_PRICES_EDITABLE)
        else:
            self._ensure_not_terminal("sales order", so.status, SALES_ORDER_OPEN)
        before = SalesOrderRead.model_validate(so).model_dump(mode="json")
        changes = data.model_dump(
            exclude_unset=True, exclude={"lines", "advance_pct", "advance_amount"}
        )
        await self._payment_term(changes, customer_id=None, default_from_party=False)
        if "salesperson_user_id" in changes:  # --- #299 salesperson
            await self._check_salesperson(changes["salesperson_user_id"])
        await self._check_locations(
            so.entity_id,
            changes.get("ship_from_location_id"),
            changes.get("bill_from_location_id"),
        )
        for field, value in changes.items():
            setattr(so, field, value)
        lines = await self._r.sales_order_lines.for_parent(so.id)
        if data.lines is not None:
            self._ensure_may_write_costs(SensitiveResource.SALES_ORDER, data.lines)
            self._ensure_lines_replaceable(SensitiveResource.SALES_ORDER, lines)
            await self._products(ln.product_id for ln in data.lines)
            await self._suppliers(ln.supplier_id for ln in data.lines)
            lines = await self._r.sales_order_lines.replace(
                so.id, build_lines(data.lines, self._ctx.tenant_id, so.id)
            )
        if data.lines is not None or "currency" in changes:
            self._check_line_currency(so.currency, data.lines or [])
        self._reprice(so, lines)
        if {"advance_pct", "advance_amount"} & touched:
            self._apply_advance(so, pct=data.advance_pct, amount=data.advance_amount)
        else:
            self._apply_advance(so, pct=so.advance_pct, amount=so.advance_amount)
        self._touch(so)
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        after = SalesOrderRead.model_validate(so).model_dump(mode="json")
        diff = changes_between(before, after)
        if data.lines is not None:
            diff["lines"] = {"changed": True}
        await self._log(
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"Updated sales order {so.ref}",
            event="sales_order.updated",
            payload={"fields": sorted(diff)},
            changes=diff,
        )
        return await self.sales_order_detail(so)

    async def transition(
        self,
        sales_order_id: uuid.UUID,
        data: SalesOrderTransition,
        *,
        expected_version: int | None,
    ) -> SalesOrderDetail:
        if data.to is SalesOrderStatus.PI_ISSUED:
            return await self.issue_pi(
                sales_order_id, ProformaIssue(), expected_version=expected_version
            )
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        if expected_version is not None:
            ensure_version(expected_version, so.version)
        current = SalesOrderStatus(so.status)
        ensure_transition(
            "sales order", SALES_ORDER_TRANSITIONS, current, data.to, reason=data.reason
        )
        if data.to is SalesOrderStatus.CONFIRMED:
            # Hard checks first (409): the buyer PO's differences must be decided (ADR 0136).
            await self._ensure_can_confirm(so)
            # Over the customer's credit limit: the order waits for a credit approval instead
            # of confirming (ADR 0132 §3); the endpoint answers 202 with the hold.
            if self._credit is not None:
                hold = await self._credit.check_confirmation(so)
                if hold is not None:
                    return await self.sales_order_detail(so)
        await self._move(so, current, data.to, reason=data.reason)
        return await self.sales_order_detail(so)

    async def _ensure_can_confirm(self, so: SalesOrder) -> None:
        """The checks that refuse a confirmation outright (409), in order, before any credit
        hold: the first that fails answers."""
        order = OrderToConfirm(
            sales_order_id=so.id, ref=so.ref, customer_id=so.customer_id, entity_id=so.entity_id
        )
        for guard in self._confirm_guards:
            await guard.ensure_can_confirm(order)

    async def _move(
        self,
        so: SalesOrder,
        current: SalesOrderStatus,
        target: SalesOrderStatus,
        *,
        reason: str | None,
    ) -> None:
        so.status = target.value
        if target is SalesOrderStatus.CONFIRMED:
            so.confirmed_at = clock.now()
        if reason:
            so.status_reason = reason
        self._touch(so)
        await self._log(
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"Sales order {so.ref}: {current.value} → {target.value}",
            event=f"sales_order.{target.value}",
            payload={
                "ref": so.ref,
                "from": current.value,
                "to": target.value,
                "reason": reason,
            },
            changes={"status": {"from": current.value, "to": target.value}},
        )
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)

    async def decide_credit(
        self,
        sales_order_id: uuid.UUID,
        data: CreditApprovalRequest,
        *,
        expected_version: int | None,
    ) -> SalesOrderDetail:
        """Approve (and so confirm) or refuse the credit of an order held over the customer's
        limit (SO-08, ADR 0132 §4)."""
        assert self._credit is not None, "credit decisions need the credit service"
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        if expected_version is not None:
            ensure_version(expected_version, so.version)
        if data.decision is CreditDecision.APPROVE:
            # Approving confirms the order: the hard checks still apply, before the hold is used.
            await self._ensure_can_confirm(so)
        hold = await self._credit.decide(so, data)
        if hold.status == CreditHoldStatus.APPROVED.value:
            current = SalesOrderStatus(so.status)
            ensure_transition(
                "sales order", SALES_ORDER_TRANSITIONS, current, SalesOrderStatus.CONFIRMED
            )
            await self._move(so, current, SalesOrderStatus.CONFIRMED, reason=None)
        return await self.sales_order_detail(so)

    async def sales_order_detail(self, so: SalesOrder) -> SalesOrderDetail:
        detail = await super().sales_order_detail(so)
        # --- #255 commissions: the sales representative's name (ADR 0411).
        if so.agent_id is not None:
            detail.agent_name = (await self._names([so.agent_id])).get(so.agent_id)
        # --- #299 salesperson
        if so.salesperson_user_id is not None:
            people = await self._salesperson_names([so])
            detail.salesperson_name = people.get(so.salesperson_user_id)
        if self._credit is not None:
            hold = await self._credit.latest_hold(so)
            if hold is not None:
                detail.credit_hold = self._credit.hold_read(hold)
        return detail

    async def issue_pi(
        self, sales_order_id: uuid.UUID, data: ProformaIssue, *, expected_version: int | None
    ) -> SalesOrderDetail:
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        if expected_version is not None:
            ensure_version(expected_version, so.version)
        await self._issue_proforma(so, pi_date=data.pi_date)
        return await self.sales_order_detail(so)

    async def create_purchase_orders(
        self, sales_order_id: uuid.UUID, data: PurchaseOrderSplitRequest
    ) -> PurchaseOrderSplit:
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        self._ensure_purchase_orders_writable()
        if SalesOrderStatus(so.status) not in PURCHASABLE:
            raise ConflictError(
                copy.ORDERS["purchase_needs_confirmed"], details={"status": so.status}
            )
        lines = await self._r.sales_order_lines.for_parent(so.id)
        ordered = await self._r.purchase_order_lines.ordered_sales_lines([ln.id for ln in lines])
        wanted = set(data.supplier_ids) if data.supplier_ids else None
        by_supplier: dict[uuid.UUID, list[SalesOrderLine]] = {}
        skipped: list[SkippedLine] = []
        for ln in lines:
            reason = None
            if ln.id in ordered:
                reason = "already_ordered"
            elif ln.supplier_id is None:
                reason = "no_supplier"
            elif wanted is not None and ln.supplier_id not in wanted:
                reason = "not_selected"
            elif ln.cancelled_qty >= ln.quantity:
                reason = "cancelled"
            if reason:
                skipped.append(SkippedLine(line_id=ln.id, line_no=ln.line_no, reason=reason))
                continue
            assert ln.supplier_id is not None
            by_supplier.setdefault(ln.supplier_id, []).append(ln)
        if not by_supplier:
            raise ConflictError(copy.ORDERS["no_lines_for_purchase"])
        no_cost = [
            ln.line_no for group in by_supplier.values() for ln in group if ln.unit_cost is None
        ]
        if no_cost:
            raise ConflictError(copy.ORDERS["lines_need_costs"], details={"lines": no_cost})
        names = {}
        for supplier_id in by_supplier:
            names[supplier_id] = (await self._party(supplier_id, PartyRole.SUPPLIER)).name

        created = []
        for supplier_id in sorted(by_supplier, key=lambda s: names[s].casefold()):
            group = by_supplier[supplier_id]
            po, _ = await self._insert_purchase_order(
                PurchaseOrder(
                    ref=await self._numbering.next("purchase_order", entity_id=so.entity_id),
                    entity_id=so.entity_id,
                    status=PurchaseOrderStatus.DRAFT.value,
                    supplier_id=supplier_id,
                    sales_order_id=so.id,
                    trade_direction=so.trade_direction,
                    # Supplier costs are kept in the order currency (ADR 0023).
                    currency=so.currency,
                    incoterm=data.incoterm.value if data.incoterm else None,
                    incoterm_place=data.incoterm_place,
                    payment_terms=data.payment_terms,
                    order_date=today(),
                    cargo_ready_date=data.cargo_ready_date,
                ),
                [
                    PurchaseOrderLine(
                        line_no=no,
                        sales_order_line_id=ln.id,
                        product_id=ln.product_id,
                        description=ln.description,
                        quantity=ln.quantity - ln.cancelled_qty,
                        unit=ln.unit,
                        packing=ln.packing,
                        unit_price=ln.unit_cost,
                    )
                    for no, ln in enumerate(group, start=1)
                ],
            )
            await self._log(
                action=AuditAction.CREATE,
                subject_type="purchase_order",
                subject_id=po.id,
                summary=f"Created purchase order {po.ref} for {names[supplier_id]} "
                f"from sales order {so.ref}",
                event="purchase_order.created",
                payload={"ref": po.ref, "sales_order_id": str(so.id), "lines": len(group)},
            )
            created.append(po)
        return PurchaseOrderSplit(
            purchase_orders=[await self.purchase_order_detail(po) for po in created],
            skipped=skipped,
        )

    # ------------------------------------------------------------ archive (ADR 0089)

    async def archive(self, sales_order_id: uuid.UUID, *, expected_version: int | None) -> None:
        """A draft typed in by hand is archived. An order from an accepted quotation, or one
        further along, is cancelled with a reason instead."""
        so = await self._require(sales_order_id, lock=True)
        from_quotation = so.quotation_id is not None
        await self._archive_record(
            so,
            subject_type=SUBJECT,
            kind="sales order",
            draft=so.status == SalesOrderStatus.DRAFT.value and not from_quotation,
            refused=copy.SALES["from_quotation" if from_quotation else "not_a_draft"].format(
                kind="sales order"
            ),
            dependents=await self._sales.queries.sales_order_dependents(so.id),
            expected_version=expected_version,
        )

    async def restore(self, sales_order_id: uuid.UUID) -> SalesOrderDetail:
        so = await self._require(sales_order_id, lock=True)
        await self._restore_record(so, subject_type=SUBJECT, kind="sales order")
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        return await self.sales_order_detail(so)

    # ------------------------------------------------------------ amendments (SO-04)

    async def amend(
        self, sales_order_id: uuid.UUID, data: SalesOrderAmend, *, expected_version: int
    ) -> SalesOrderDetail:
        """Change an agreed order with a reason: a new version with field-level changes. Lines
        keep their ids (and their shipments and purchase orders); a PI already issued is drafted
        again with the same number (ADR 0088)."""
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        ensure_version(expected_version, so.version)
        if so.status not in AMENDABLE:
            raise ConflictError(
                copy.SALES["amend_status"], details={"code": "amend_status", "status": so.status}
            )
        lines = await self._r.sales_order_lines.for_parent(so.id)
        before_header = self._header_json(so)
        before_lines = {ln.id: self._line_json(ln) for ln in lines}
        changes = data.changes
        header = changes.model_dump(
            exclude_unset=True, exclude={"lines", "advance_pct", "advance_amount"}
        )
        await self._payment_term(header, customer_id=None, default_from_party=False)
        for field, value in header.items():
            setattr(so, field, value)
        if changes.lines is not None:
            lines = await self._amend_lines(so, lines, changes.lines)
        self._reprice(so, lines)
        if {"advance_pct", "advance_amount"} & changes.model_fields_set:
            self._apply_advance(so, pct=changes.advance_pct, amount=changes.advance_amount)
        else:
            self._apply_advance(so, pct=so.advance_pct, amount=so.advance_amount)
        if so.pi_number is not None and so.pricing_status != PricingStatus.COMPLETE.value:
            raise ConflictError(
                copy.ORDERS["pi_needs_lines"],
                details={"missing": so.pricing_missing, "text": missing_text(so.pricing_missing)},
            )
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        after_lines = {ln.id: self._line_json(ln) for ln in lines}
        after_header = self._header_json(so)
        diff = changes_between(before_header, after_header)
        diff |= _line_diff(before_lines, after_lines)
        if not diff:
            raise ConflictError(copy.SALES["amend_nothing"], details={"code": "amend_nothing"})
        so.amendment_no += 1
        if so.amendment_no == 1:
            await self._add_version(
                so, 0, None, {}, {"order": before_header, "lines": list(before_lines.values())}
            )
        await self._add_version(
            so,
            so.amendment_no,
            data.reason,
            diff,
            {"order": after_header, "lines": list(after_lines.values())},
        )
        self._touch(so)
        await self._log(
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"Amended sales order {so.ref} (amendment {so.amendment_no}): {data.reason}"[
                :500
            ],
            event="sales_order.amended",
            payload={
                "ref": so.ref,
                "amendment_no": so.amendment_no,
                "reason": data.reason,
                "fields": sorted(k for k in diff if k.rsplit(".", 1)[-1] not in COST_KEYS),
            },
            changes={**diff, "reason": {"from": None, "to": data.reason}},
        )
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        await self._draft_proforma(so)
        return await self.sales_order_detail(so)

    @staticmethod
    def _header_json(so: SalesOrder) -> dict[str, Any]:
        data = SalesOrderRead.model_validate(so).model_dump(mode="json")
        for key in ("version", "created_at", "updated_at", "costs_visible", "amendment_no"):
            data.pop(key, None)
        return data

    @staticmethod
    def _line_json(ln: SalesOrderLine) -> dict[str, Any]:
        return SalesOrderLineRead.model_validate(ln).model_dump(mode="json")

    async def _add_version(
        self,
        so: SalesOrder,
        version_no: int,
        reason: str | None,
        changes: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> None:
        await self._sales.versions.add(
            SalesOrderVersion(
                tenant_id=self._ctx.tenant_id,
                sales_order_id=so.id,
                version_no=version_no,
                reason=reason,
                changes=changes,
                snapshot=snapshot,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )

    async def _amend_lines(
        self,
        so: SalesOrder,
        lines: builtins.list[SalesOrderLine],
        wanted: builtins.list[SalesOrderAmendLine],
    ) -> builtins.list[SalesOrderLine]:
        self._ensure_may_write_costs(SensitiveResource.SALES_ORDER, wanted)
        await self._products(ln.product_id for ln in wanted)
        await self._suppliers(ln.supplier_id for ln in wanted)
        self._check_line_currency(so.currency, wanted)
        existing = {ln.id: ln for ln in lines}
        keep_cost = not self._sees(FieldClass.COST, SensitiveResource.SALES_ORDER)
        keep_supplier = not self._sees(FieldClass.SUPPLIER, SensitiveResource.SALES_ORDER)
        allocated, unconverted = self._allocated(
            lines, await self._sales.queries.shipment_lines(list(existing))
        )
        on_po = await self._r.purchase_order_lines.ordered_sales_lines(list(existing))
        seen: set[uuid.UUID] = set()
        next_no = max((ln.line_no for ln in lines), default=0) + 1
        out: list[SalesOrderLine] = []
        for item in wanted:
            if item.id is None:
                line = SalesOrderLine(
                    tenant_id=self._ctx.tenant_id,
                    sales_order_id=so.id,
                    line_no=next_no,
                    cancelled_qty=Decimal(0),
                    cost_source=CostSource.MANUAL.value if item.unit_cost is not None else None,
                )
                next_no += 1
                self._set_line(line, item)
                out.append(await self._r.sales_order_lines.add(line))
                continue
            line_or_none = existing.get(item.id)
            if line_or_none is None:
                raise UnprocessableError(
                    copy.SALES["amend_line_unknown"].format(line=item.id),
                    details={"code": "amend_line_unknown"},
                )
            line = line_or_none
            if item.id in seen:
                raise UnprocessableError(
                    copy.SALES["amend_line_twice"].format(line=line.line_no),
                    details={"code": "amend_line_twice"},
                )
            seen.add(item.id)
            in_use = item.id in on_po or item.id in allocated or item.id in unconverted
            if in_use and (item.product_id != line.product_id or item.unit != line.unit):
                raise ConflictError(
                    copy.SALES["amend_product_in_use"].format(line=line.line_no),
                    details={"code": "line_in_use", "line_no": line.line_no},
                )
            floor = line.cancelled_qty + allocated.get(item.id, Decimal(0))
            if item.quantity < floor:
                raise ConflictError(
                    copy.SALES["amend_qty_below"].format(
                        line=line.line_no, qty=format(floor.normalize(), "f"), unit=line.unit
                    ),
                    details={
                        "code": "quantity_below_committed",
                        "line_no": line.line_no,
                        "minimum": format(floor, "f"),
                    },
                )
            # Costs and suppliers the caller can't see are kept as they are (ADR 0145).
            kept_cost = (line.unit_cost, line.cost_source, line.cost_source_ref)
            kept_supplier = line.supplier_id
            if item.unit_cost != line.unit_cost:
                line.cost_source = CostSource.MANUAL.value if item.unit_cost is not None else None
                line.cost_source_ref = None
            self._set_line(line, item)
            if keep_cost:
                line.unit_cost, line.cost_source, line.cost_source_ref = kept_cost
            if keep_supplier:
                line.supplier_id = kept_supplier
            out.append(line)
        for line_id, line in existing.items():
            if line_id in seen:
                continue
            if (
                line_id in on_po
                or line_id in allocated
                or line_id in unconverted
                or line.cancelled_qty > 0
                or line.opening_shipped_qty > 0
            ):
                raise ConflictError(
                    copy.SALES["amend_line_in_use"].format(line=line.line_no),
                    details={"code": "line_in_use", "line_no": line.line_no},
                )
            await self._r.sales_order_lines.delete(line)
        return sorted(out, key=lambda ln: ln.line_no)

    @staticmethod
    def _set_line(line: SalesOrderLine, item: SalesOrderAmendLine) -> None:
        line.product_id = item.product_id
        line.description = item.description
        line.quantity = item.quantity
        line.unit = item.unit
        line.packing = item.packing
        line.unit_price = item.unit_price
        line.discount_pct = item.discount_pct
        line.unit_cost = item.unit_cost
        line.supplier_id = item.supplier_id
        # --- #640 line tax rate: only when sent, so clients that don't know the field keep it;
        # an explicit null clears it.
        if "tax_rate_pct" in item.model_fields_set:
            line.tax_rate_pct = item.tax_rate_pct

    async def versions(self, sales_order_id: uuid.UUID) -> SalesOrderVersions:
        so = await self._require(sales_order_id)
        rows = await self._sales.versions.for_order(so.id)
        hidden = hidden_keys(self._policy, SensitiveResource.SALES_ORDER)
        return SalesOrderVersions(
            sales_order_id=so.id,
            ref=so.ref,
            amendment_no=so.amendment_no,
            versions=[
                SalesOrderVersionRead(
                    version_no=r.version_no,
                    reason=r.reason,
                    changes=_redact(r.changes, hidden) if hidden else r.changes,
                    snapshot=_redact(r.snapshot, hidden) if hidden else r.snapshot,
                    created_at=r.created_at,
                    created_by=r.created_by,
                )
                for r in rows
            ],
        )

    # ------------------------------------------------------------ cancel / short-close (SO-05)

    async def cancel_line(
        self,
        sales_order_id: uuid.UUID,
        line_id: uuid.UUID,
        data: LineCancelRequest,
        *,
        expected_version: int | None,
    ) -> SalesOrderDetail:
        """Cancel part of a line, or (without a quantity) short-close its open balance: what is
        neither cancelled nor on a live shipment. The priced quantity stays (ADR 0088)."""
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        if expected_version is not None:
            ensure_version(expected_version, so.version)
        if so.status not in CANCELLABLE:
            raise ConflictError(
                copy.SALES["cancel_status"], details={"code": "cancel_status", "status": so.status}
            )
        lines = await self._r.sales_order_lines.for_parent(so.id)
        line = next((ln for ln in lines if ln.id == line_id), None)
        if line is None:
            raise NotFoundError(copy.SALES["line_not_found"])
        allocated, _ = self._allocated([line], await self._sales.queries.shipment_lines([line.id]))
        open_qty = line.quantity - line.cancelled_qty - allocated.get(line.id, Decimal(0))
        kind = CancellationKind.SHORT_CLOSE if data.qty is None else CancellationKind.CANCEL
        qty = open_qty if data.qty is None else data.qty
        if open_qty <= 0:
            raise ConflictError(
                copy.SALES["nothing_to_cancel"].format(line=line.line_no),
                details={"code": "nothing_to_cancel", "line_no": line.line_no},
            )
        if qty > open_qty:
            raise ConflictError(
                copy.SALES["cancel_too_much"].format(
                    qty=format(open_qty.normalize(), "f"), unit=line.unit, line=line.line_no
                ),
                details={
                    "code": "cancel_too_much",
                    "line_no": line.line_no,
                    "open": format(open_qty, "f"),
                },
            )
        before = line.cancelled_qty
        line.cancelled_qty = before + qty
        await self._sales.cancellations.add(
            SalesOrderLineCancellation(
                tenant_id=self._ctx.tenant_id,
                sales_order_id=so.id,
                sales_order_line_id=line.id,
                kind=kind.value,
                quantity=qty,
                unit=line.unit,
                reason=data.reason,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        self._touch(so)
        verb = "Short-closed" if kind is CancellationKind.SHORT_CLOSE else "Cancelled"
        await self._log(
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=so.id,
            summary=f"{verb} {format(qty.normalize(), 'f')} {line.unit} of line {line.line_no} "
            f"on sales order {so.ref}: {data.reason}"[:500],
            event="sales_order.line_cancelled",
            payload={
                "ref": so.ref,
                "line_no": line.line_no,
                "kind": kind.value,
                "quantity": format(qty, "f"),
                "unit": line.unit,
                "reason": data.reason,
            },
            changes={
                f"lines.{line.line_no}.cancelled_qty": {
                    "from": format(before, "f"),
                    "to": format(line.cancelled_qty, "f"),
                }
            },
        )
        await self._r.sales_orders.flush()
        await self._r.sales_orders.refresh(so)
        return await self.sales_order_detail(so)

    # ------------------------------------------------------------ fulfilment (SO-02b, RPT-03)

    @staticmethod
    def _allocated(
        lines: builtins.list[SalesOrderLine], facts: builtins.list[ShipmentLineFact]
    ) -> tuple[dict[uuid.UUID, Decimal], dict[uuid.UUID, set[str]]]:
        """Quantities on live shipments per order line, in the line's unit; and the shipment
        units that couldn't be converted (those lines count as in use)."""
        units = {ln.id: ln.unit for ln in lines}
        # What shipped before the workspace started is committed like cargo on a shipment.
        allocated: dict[uuid.UUID, Decimal] = {
            ln.id: ln.opening_shipped_qty for ln in lines if ln.opening_shipped_qty > 0
        }
        unconverted: dict[uuid.UUID, set[str]] = {}
        for f in facts:
            target = units.get(f.sales_order_line_id)
            if target is None:
                continue
            qty = _in_unit(f.quantity, f.unit, target)
            if qty is None:
                unconverted.setdefault(f.sales_order_line_id, set()).add(f.unit)
                continue
            allocated[f.sales_order_line_id] = (
                allocated.get(f.sales_order_line_id, Decimal(0)) + qty
            )
        return allocated, unconverted

    async def fulfilment(self, sales_order_id: uuid.UUID) -> Fulfilment:
        so = await self._require(sales_order_id)
        lines = await self._r.sales_order_lines.for_parent(so.id)
        ids = [ln.id for ln in lines]
        facts = await self._sales.queries.shipment_lines(ids)
        purchased = await self._sales.queries.purchased(ids)
        cancellations = await self._sales.cancellations.for_order(so.id)
        out: list[FulfilmentLine] = []
        for ln in lines:
            mine = [f for f in facts if f.sales_order_line_id == ln.id]
            allocated = shipped = ln.opening_shipped_qty
            bad: set[str] = set()
            shipments: list[FulfilmentShipment] = []
            for f in mine:
                is_shipped = (
                    f.ops_state in SHIPPED_STATES
                    or f.shipment_status == ShipmentStatus.CLOSED.value
                )
                shipments.append(
                    FulfilmentShipment(
                        shipment_id=f.shipment_id,
                        ref=f.shipment_ref,
                        status=f.shipment_status,
                        ops_state=f.ops_state,
                        quantity=f.quantity,
                        unit=f.unit,
                        shipped=is_shipped,
                    )
                )
                qty = _in_unit(f.quantity, f.unit, ln.unit)
                if qty is None:
                    bad.add(f.unit)
                    continue
                allocated += qty
                if is_shipped:
                    shipped += qty
            bought = Decimal(0)
            for qty, unit in purchased.get(ln.id, []):
                converted = _in_unit(qty, unit, ln.unit)
                if converted is None:
                    bad.add(unit)
                else:
                    bought += converted
            out.append(
                FulfilmentLine(
                    line_id=ln.id,
                    line_no=ln.line_no,
                    product_id=ln.product_id,
                    description=ln.description,
                    unit=ln.unit,
                    ordered=ln.quantity,
                    cancelled=ln.cancelled_qty,
                    allocated=allocated,
                    shipped=shipped,
                    opening_shipped=ln.opening_shipped_qty,
                    balance=ln.quantity - ln.cancelled_qty - shipped,
                    unallocated=ln.quantity - ln.cancelled_qty - allocated,
                    purchased=bought,
                    shipments=shipments,
                    cancellations=[
                        LineCancellationRead.model_validate(c)
                        for c in cancellations
                        if c.sales_order_line_id == ln.id
                    ],
                    unconverted_units=sorted(bad),
                )
            )
        return Fulfilment(
            sales_order_id=so.id,
            ref=so.ref,
            status=so.status,
            fully_shipped=bool(out) and all(line.balance <= 0 for line in out),
            lines=out,
        )

    # ------------------------------------------------------------ required documents (SO-02c)

    async def requirements(
        self, sales_order_id: uuid.UUID, *, mode: TransportMode = TransportMode.SEA
    ) -> OrderRequirements:
        """What the rule packs require for this order, computed by the same engine as a
        shipment's (ADR 0032; never by a model), with the status of the order's documents."""
        if self._rule_packs is None:  # pragma: no cover - wiring error
            raise RuntimeError("rule packs are not wired for this service")
        so = await self._require(sales_order_id)
        facts = await self._rule_facts(so, mode)
        rules = await PartyDocumentRequirementRepository(self._r.sales_orders.db).live_for_party(
            so.customer_id
        )
        preview = await self._rule_packs.preview(facts, buyer=buyer_pack(rules))
        shipments = await self._sales.queries.live_shipment_ids(so.id)
        documents = await self._sales.queries.order_documents(so.id, shipments)
        out: list[OrderRequiredDocument] = []
        for doc in preview.documents:
            status, document_id = _document_status(doc.document_type_code, documents)
            out.append(
                OrderRequiredDocument(**doc.model_dump(), status=status, document_id=document_id)
            )
        return OrderRequirements(
            sales_order_id=so.id,
            source=preview.source,
            packs=preview.packs,
            facts=OrderRequirementFacts(
                trade_direction=facts.trade_direction.value,
                origin_country=facts.origin_country,
                destination_country=facts.destination_country,
                transport_mode=facts.transport_mode.value,
                incoterm=facts.incoterm,
                payment_method=facts.payment_method.value if facts.payment_method else None,
                lc_present=facts.lc_present,
                hs_codes=list(facts.hs_codes),
                product_categories=[c.value for c in facts.product_categories],
                product_flags=[f.value for f in facts.product_flags],
                on_date=preview.on_date,
            ),
            documents=out,
        )

    async def _rule_facts(self, so: SalesOrder, mode: TransportMode) -> RuleFacts:
        lines = await self._r.sales_order_lines.for_parent(so.id)
        products = await self._sales.queries.product_facts([ln.product_id for ln in lines])
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        home = (tenant.country if tenant is not None else None) or UNKNOWN_COUNTRY
        customer = (await self._r.lookups.parties([so.customer_id])).get(so.customer_id)
        abroad = (customer.country if customer is not None else None) or UNKNOWN_COUNTRY
        direction = TradeDirection(so.trade_direction)
        origin, destination = (
            (home, abroad) if direction is TradeDirection.EXPORT else (UNKNOWN_COUNTRY, home)
        )
        payment = _PAYMENT.get(so.payment_method or "")
        if (
            payment is None
            and so.payment_method is not None
            and so.payment_method in RulePaymentMethod.__members__.values()
        ):
            payment = RulePaymentMethod(so.payment_method)
        hs = sorted(
            {
                digits
                for p in products
                if p.hs_code
                and re.fullmatch(r"\d{4,12}", digits := re.sub(r"[\s.\-]", "", p.hs_code))
            }
        )
        categories = sorted(
            {
                ProductCategory(p.category)
                for p in products
                if p.category is not None and p.category in ProductCategory.__members__.values()
            }
        )
        flags: set[ProductFlag] = set()
        for p in products:
            if p.is_dg:
                flags.add(ProductFlag.DANGEROUS_GOODS)
            flags.update(ProductFlag(f) for f in p.flags if f in ProductFlag.__members__.values())
        return RuleFacts(
            trade_direction=direction,
            origin_country=origin,
            destination_country=destination,
            transport_mode=mode,
            incoterm=so.incoterm,
            payment_method=payment,
            hs_codes=hs,
            product_categories=categories,
            product_flags=sorted(flags),
            on_date=so.latest_ship_date,
        )

    # ------------------------------------------------------------ helpers

    async def _require(self, sales_order_id: uuid.UUID, *, lock: bool = False) -> SalesOrder:
        so = await self._r.sales_orders.get_one(sales_order_id, lock=lock)
        if so is None:
            raise NotFoundError(
                copy.ORDERS["sales_order_not_found"],
                context={"sales_order_id": str(sales_order_id)},
            )
        return so

    async def _reads(self, rows: builtins.list[SalesOrder]) -> builtins.list[SalesOrderRead]:
        # --- #255 commissions: the representatives' names come in the same lookup.
        names = await self._names([*(r.customer_id for r in rows), *(r.agent_id for r in rows)])
        names |= await self._salesperson_names(rows)  # --- #299 salesperson
        return [self.sales_order_read(r, names) for r in rows]

    # --- #255 commissions: the sales representative on an order (ADR 0411)

    def sales_order_read(self, so: SalesOrder, names: dict[uuid.UUID, str]) -> SalesOrderRead:
        read = super().sales_order_read(so, names)
        # --- #299 salesperson: user names share the lookup dict (ids never collide)
        if so.salesperson_user_id is not None:
            read = read.model_copy(update={"salesperson_name": names.get(so.salesperson_user_id)})
        if so.agent_id is None:
            return read
        return read.model_copy(update={"agent_name": names.get(so.agent_id)})

    async def set_agent(
        self,
        sales_order_id: uuid.UUID,
        data: SalesOrderAgentSet,
        *,
        expected_version: int,
        picker: OrderAgentPicker,
    ) -> SalesOrderAgentRead:
        """Set (or remove) the representative who brought the order. Without an explicit
        agreement, the one active agreement covering the order's buyer, destination and date
        applies (`picker`); none leaves the agreement empty with a warning."""
        so = await self._require(sales_order_id, lock=True)
        self._ensure_live(so)
        self._ensure_not_terminal("sales order", so.status, SALES_ORDER_OPEN)
        ensure_version(expected_version, so.version)
        warnings: builtins.list[CommissionWarning] = []
        agent_name: str | None = None
        agreement_id: uuid.UUID | None = None
        if data.agent_id is None:
            if data.commission_agreement_id is not None:
                raise UnprocessableError(
                    copy.COMMISSIONS["agreement_needs_party"],
                    details={"code": "agreement_not_applicable"},
                )
        else:
            pick = await picker.pick_for_order(
                data.agent_id,
                buyer_id=so.customer_id,
                on=commission_order_date(pi_date=so.pi_date, created_on=so.created_at.date()),
                explicit_id=data.commission_agreement_id,
            )
            agent_name, agreement_id, warnings = (
                pick.agent_name,
                pick.commission_agreement_id,
                list(pick.warnings),
            )
        before = {
            "agent_id": _text(so.agent_id),
            "commission_agreement_id": _text(so.commission_agreement_id),
        }
        after = {"agent_id": _text(data.agent_id), "commission_agreement_id": _text(agreement_id)}
        if before != after:
            so.agent_id = data.agent_id
            so.commission_agreement_id = agreement_id
            self._touch(so)
            await self._r.sales_orders.flush()
            await self._r.sales_orders.refresh(so)
            summary = (
                copy.COMMISSIONS["order_agent_set"].format(ref=so.ref, representative=agent_name)
                if data.agent_id is not None
                else copy.COMMISSIONS["order_agent_cleared"].format(ref=so.ref)
            )
            await self._log(
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=so.id,
                summary=summary[:500],
                event="sales_order.agent_set",
                payload=after,
                changes=changes_between(before, after),
            )
        names = await self._names([so.customer_id, so.agent_id])
        names |= await self._salesperson_names([so])  # --- #299 salesperson
        read = self.sales_order_read(so, names)
        return SalesOrderAgentRead(**read.model_dump(), warnings=warnings)

    # --- #299 salesperson (ADR 0394, Sales section)

    def _members(self) -> MemberDirectory:
        return MemberDirectory(self._r.sales_orders.db)

    async def _check_salesperson(self, user_id: uuid.UUID | None) -> None:
        """A salesperson is an active member of the workspace (422 otherwise)."""
        if user_id is not None and user_id not in await self._members().by_ids([user_id]):
            raise UnprocessableError(
                copy.SALESPERSON["not_member"],
                details={"code": "salesperson_not_member", "field": "salesperson_user_id"},
            )

    async def _salesperson_for(self, data: SalesOrderCreate) -> uuid.UUID | None:
        """The order's salesperson: the one sent (checked); else the buyer's while they are an
        active member; else the creating member when their role is sales; else none."""
        if "salesperson_user_id" in data.model_fields_set:
            await self._check_salesperson(data.salesperson_user_id)
            return data.salesperson_user_id
        buyer = await PartyRepository(self._r.sales_orders.db).get(data.customer_id)
        wanted = [
            u for u in (buyer.salesperson_user_id if buyer else None, self._ctx.actor_id) if u
        ]
        members = await self._members().by_ids(wanted) if wanted else {}
        if buyer is not None and buyer.salesperson_user_id in members:
            return buyer.salesperson_user_id
        actor = members.get(self._ctx.actor_id) if self._ctx.actor_id else None
        return actor.user_id if actor is not None and actor.role is Role.SALES else None

    async def _salesperson_names(self, rows: builtins.list[SalesOrder]) -> dict[uuid.UUID, str]:
        ids = list(dict.fromkeys(r.salesperson_user_id for r in rows if r.salesperson_user_id))
        if not ids:
            return {}
        return {k: m.full_name for k, m in (await self._members().by_ids(ids)).items()}

    # --- end #299


def _text(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


def _in_unit(qty: Decimal, from_unit: str, to_unit: str) -> Decimal | None:
    try:
        return convert(qty, from_unit, to_unit)
    except (IncompatibleUnitsError, ValueError):
        return None


def _line_diff(
    before: dict[uuid.UUID, dict[str, Any]], after: dict[uuid.UUID, dict[str, Any]]
) -> dict[str, Any]:
    """Field-level changes per line (`lines.<line_no>.<field>`); added and removed lines whole."""
    out: dict[str, Any] = {}
    for line_id in sorted(set(before) | set(after), key=str):
        old, new = before.get(line_id), after.get(line_id)
        if old is None and new is not None:
            out[f"lines.{new['line_no']}"] = {"from": None, "to": _line_summary(new)}
        elif new is None and old is not None:
            out[f"lines.{old['line_no']}"] = {"from": _line_summary(old), "to": None}
        elif old is not None and new is not None:
            for field in (*LINE_FIELDS, "line_total"):
                if old.get(field) != new.get(field):
                    out[f"lines.{new['line_no']}.{field}"] = {
                        "from": old.get(field),
                        "to": new.get(field),
                    }
    return out


def _line_summary(line: dict[str, Any]) -> dict[str, Any]:
    return {k: line.get(k) for k in ("description", "quantity", "unit", "unit_price", "line_total")}


_DOC_STATUS = {
    "draft": "received",
    "in_review": "in_review",
    "discrepancy": "in_review",
    "approved": "approved",
    "issued": "approved",
    "submitted": "approved",
    "accepted": "approved",
}
_RANK = {"missing": 0, "received": 1, "in_review": 2, "approved": 3}


def _document_status(
    code: str, documents: builtins.list[DocumentFact]
) -> tuple[str, uuid.UUID | None]:
    """The best status among the order's current documents of this type (as for shipments)."""
    best: tuple[int, Any, DocumentFact] | None = None
    for doc in documents:
        if doc.document_type_code != code:
            continue
        status = _DOC_STATUS.get(doc.status, "missing")
        key = (_RANK[status], doc.created_at, doc)
        if best is None or key[:2] > best[:2]:
            best = key
    if best is None:
        return "missing", None
    return _DOC_STATUS.get(best[2].status, "missing"), best[2].id


# --- #255 commissions (ADR 0411)
from app.schemas.commission import (  # noqa: E402
    CommissionWarning,
    SalesOrderAgentRead,
    SalesOrderAgentSet,
)
from app.services.commission_agreement_service import (  # noqa: E402
    OrderAgentPicker,
)
from app.services.commission_agreement_service import (  # noqa: E402
    order_date as commission_order_date,
)
