"""Credit limits, a customer's exposure and the credit check when a sales order is confirmed
(PTY-03e, PTY-11, SO-08; ADR 0132).

Exposure = open orders + shipped-not-invoiced + unpaid invoices, group-wide, in the workspace base
currency, each amount counted once and converted once with the newest recorded rate within 30
days. Confirming an order over a limit (or when something can't be converted) holds it for a
person's credit approval instead of confirming it; approving confirms it.
"""

from __future__ import annotations

import builtins
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.core import clock, copy
from app.core.constants import AuditAction, Role
from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from app.core.http import ensure_version
from app.core.masters_constants import (
    CreditDecision,
    CreditHoldReason,
    CreditHoldStatus,
    CreditLimitSource,
    CreditLimitState,
    ExposureStatus,
)
from app.core.order_constants import SalesOrderStatus
from app.core.permissions import Permission
from app.core.sales_constants import FX_MAX_AGE_DAYS
from app.core.tenancy import TenantContext
from app.models.credit import PartyCreditLimit, SalesOrderCreditHold
from app.models.orders import SalesOrder
from app.models.party import Party
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.company import ApprovalLimitSettingsRepository
from app.repositories.credit import (
    Amount,
    CreditHoldRepository,
    ExposureRepository,
    PartyCreditLimitRepository,
)
from app.repositories.entity import LegalEntityRepository
from app.repositories.identity import TenantRepository
from app.repositories.membership import MembershipRepository
from app.repositories.party import PartyRepository
from app.repositories.payments import FxRateRepository
from app.schemas.credit import (
    CreditApprovalRequest,
    CreditHoldRead,
    CreditLimitCreate,
    CreditLimitRead,
    CreditLimitUpdate,
    ExposureAmount,
    ExposureLimit,
    ExposureRead,
    UnvaluedShipment,
)
from app.services.fx_convert import Converter
from app.services.order_support import Actor
from app.services.payments.matching import FxRate
from app.services.record_support import ensure_can_see_archived, jsonable
from app.services.subject_access import ensure_not_archived

PARTY = "party"
SALES_ORDER = "sales_order"
# Orders whose confirmation the credit approval completes.
CONFIRMABLE = frozenset({SalesOrderStatus.DRAFT.value, SalesOrderStatus.PI_ISSUED.value})
HUNDRED = Decimal(100)


def limit_state(limit: PartyCreditLimit, on: date) -> CreditLimitState:
    if limit.valid_from is not None and limit.valid_from > on:
        return CreditLimitState.UPCOMING
    if limit.valid_to is not None and limit.valid_to < on:
        return CreditLimitState.EXPIRED
    return CreditLimitState.ACTIVE


@dataclass(frozen=True)
class _Limit:
    id: uuid.UUID | None
    source: CreditLimitSource
    amount: Decimal
    currency: str
    valid_to: date | None


class CreditService:
    def __init__(
        self,
        ctx: TenantContext,
        *,
        limits: PartyCreditLimitRepository,
        holds: CreditHoldRepository,
        exposure: ExposureRepository,
        parties: PartyRepository,
        entities: LegalEntityRepository,
        tenants: TenantRepository,
        fx_rates: FxRateRepository,
        memberships: MembershipRepository,
        approval_limits: ApprovalLimitSettingsRepository,
        audit: AuditRepository,
        events: EventRepository,
        actor: Actor | None = None,
        permissions: frozenset[Permission] = frozenset(),
    ) -> None:
        self._ctx = ctx
        self._limits = limits
        self._holds = holds
        self._exposure = exposure
        self._parties = parties
        self._entities = entities
        self._tenants = tenants
        self._fx_rates = fx_rates
        self._memberships = memberships
        self._approval_limits = approval_limits
        self._audit = audit
        self._events = events
        self._actor = actor
        self._permissions = actor.permissions if actor is not None else permissions

    @property
    def amounts_visible(self) -> bool:
        """Exposure amounts include receivables: finance and approvers (ADR 0044, 0132 §5)."""
        return bool({Permission.FINANCE_READ, Permission.APPROVALS_DECIDE} & self._permissions)

    # ================================================================ limits

    async def list_limits(
        self, party_id: uuid.UUID, *, include_archived: bool = False
    ) -> builtins.list[CreditLimitRead]:
        ensure_can_see_archived(self._permissions, include_archived)
        await self._party(party_id)
        today = clock.now().date()
        rows = await self._limits.for_party(party_id, include_archived=include_archived)
        return [self._limit_read(r, today) for r in rows]

    async def get_limit(self, party_id: uuid.UUID, limit_id: uuid.UUID) -> CreditLimitRead:
        await self._party(party_id)
        return self._limit_read(await self._require_limit(party_id, limit_id), clock.now().date())

    async def create_limit(self, party_id: uuid.UUID, data: CreditLimitCreate) -> CreditLimitRead:
        party = await self._party(party_id, write=True)
        await self._check_overlap(party.id, data.source.value, data.valid_from, data.valid_to, None)
        row = await self._limits.add(
            PartyCreditLimit(
                tenant_id=self._ctx.tenant_id,
                party_id=party.id,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **data.model_dump(mode="python") | {"source": data.source.value},
            )
        )
        read = self._limit_read(row, clock.now().date())
        await self._log_limit(
            party,
            row,
            copy.CREDIT["added"].format(
                source=read.source_label, currency=row.currency, amount=f"{row.amount:,}"
            ),
            "party.credit_limit_added",
            {
                f"credit_limit.{row.id}.{k}": {"from": None, "to": jsonable(getattr(row, k))}
                for k in ("source", "amount", "currency", "valid_from", "valid_to")
            },
        )
        return read

    async def update_limit(
        self,
        party_id: uuid.UUID,
        limit_id: uuid.UUID,
        data: CreditLimitUpdate,
        *,
        expected_version: int,
    ) -> CreditLimitRead:
        party = await self._party(party_id, write=True)
        row = await self._require_limit(party_id, limit_id, lock=True)
        ensure_not_archived(row.archived_at)
        ensure_version(expected_version, row.version)
        changes = data.model_dump(exclude_unset=True)
        valid_from = changes.get("valid_from", row.valid_from)
        valid_to = changes.get("valid_to", row.valid_to)
        if valid_from and valid_to and valid_to < valid_from:
            raise ConflictError(copy.CREDIT["dates"], details={"code": "credit_limit_dates"})
        if row.source == CreditLimitSource.CREDIT_INSURER.value and changes.get(
            "insurer_name", row.insurer_name
        ) in (None, ""):
            raise ConflictError(
                copy.CREDIT["insurer_required"], details={"code": "credit_insurer_required"}
            )
        await self._check_overlap(party.id, row.source, valid_from, valid_to, row.id)
        diff: dict[str, Any] = {}
        for field, value in changes.items():
            if getattr(row, field) != value:
                diff[f"credit_limit.{row.id}.{field}"] = {
                    "from": jsonable(getattr(row, field)),
                    "to": jsonable(value),
                }
                setattr(row, field, value)
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._limits.flush()
        await self._limits.refresh(row)
        read = self._limit_read(row, clock.now().date())
        if diff:
            await self._log_limit(
                party,
                row,
                copy.CREDIT["updated"].format(source=read.source_label),
                "party.credit_limit_updated",
                diff,
            )
        return read

    async def archive_limit(
        self, party_id: uuid.UUID, limit_id: uuid.UUID, *, expected_version: int
    ) -> None:
        party = await self._party(party_id, write=True)
        row = await self._require_limit(party_id, limit_id, lock=True)
        ensure_not_archived(row.archived_at)
        ensure_version(expected_version, row.version)
        row.archived_at = clock.now()
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._limits.flush()
        await self._log_limit(
            party,
            row,
            copy.CREDIT["archived"].format(
                source=copy.CREDIT_SOURCE_LABELS.get(row.source, row.source)
            ),
            "party.credit_limit_archived",
            {f"credit_limit.{row.id}.archived_at": {"from": None, "to": jsonable(row.archived_at)}},
        )

    # ================================================================ exposure

    async def exposure(
        self, party_id: uuid.UUID, *, order_id: uuid.UUID | None = None
    ) -> ExposureRead:
        party = await self._party(party_id)
        order = None
        if order_id is not None:
            if Permission.TRADE_READ not in self._permissions:
                raise PermissionDeniedError("You don't have permission to do that.")
            order = await self._exposure.projectable_order(party_id, order_id)
            if order is None:
                raise NotFoundError(
                    copy.ORDERS["sales_order_not_found"], context={"sales_order_id": str(order_id)}
                )
        return await self._compute(party, order)

    async def _compute(self, party: Party, order: SalesOrder | None) -> ExposureRead:
        tenant = await self._tenants.get(self._ctx.tenant_id)
        assert tenant is not None
        base = tenant.base_currency
        on = clock.now().date()
        unpaid = await self._exposure.unpaid_invoices(party.id)
        shipped = await self._exposure.shipped_not_invoiced(party.id)
        orders = await self._exposure.open_orders(
            party.id, include=order.id if order is not None else None
        )
        invoiced = await self._exposure.invoiced_per_order([o.id for o in orders])
        shipped_per_order: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(dict)
        shipped_amounts: dict[str, list[Decimal]] = defaultdict(list)
        unvalued = []
        for s in shipped:
            if s.value is None or s.currency is None:
                unvalued.append(UnvaluedShipment(shipment_id=s.shipment_id, ref=s.ref))
                continue
            shipped_amounts[s.currency].append(s.value)
            if s.sales_order_id is not None:
                bucket = shipped_per_order[s.sales_order_id]
                bucket[s.currency] = bucket.get(s.currency, Decimal(0)) + s.value
        order_amounts: dict[str, list[Decimal]] = defaultdict(list)
        for o in orders:
            # What is invoiced or counted as shipped-not-invoiced isn't counted again here.
            remaining = (
                o.total
                - invoiced.get(o.id, {}).get(o.currency, Decimal(0))
                - shipped_per_order.get(o.id, {}).get(o.currency, Decimal(0))
            )
            if remaining > 0:
                order_amounts[o.currency].append(remaining)
        limits = await self._active_limits(party, on)
        currencies = sorted(
            {a.currency for a in unpaid}
            | set(shipped_amounts)
            | set(order_amounts)
            | {lim.currency for lim in limits}
            | ({order.currency} if order is not None else set())
            | {base}
        )
        rates = await self._fx_rates.around(currencies, on=on, max_age_days=FX_MAX_AGE_DAYS)
        converter = Converter(
            [FxRate(r.base, r.quote, r.rate_date, r.rate, r.id) for r in rates], base, on
        )
        unconverted: list[ExposureAmount] = []
        total = Decimal(0)

        def amounts(rows: builtins.list[Amount]) -> builtins.list[ExposureAmount]:
            nonlocal total
            out = []
            for a in rows:
                converted = converter.convert(a.amount, a.currency)
                item = ExposureAmount(
                    currency=a.currency,
                    amount=a.amount,
                    count=a.count,
                    base_amount=converted.amount if converted else None,
                )
                if converted is None:
                    if a.amount != 0:
                        unconverted.append(item)
                else:
                    total += converted.amount
                out.append(item)
            return out

        def grouped(by_currency: dict[str, list[Decimal]]) -> builtins.list[Amount]:
            return [
                Amount(cur, sum(values, Decimal(0)), len(values))
                for cur, values in sorted(by_currency.items())
            ]

        open_orders = amounts(grouped(order_amounts))
        shipped_not_invoiced = amounts(grouped(shipped_amounts))
        unpaid_invoices = amounts(unpaid)
        limit_reads = []
        for lim in limits:
            converted = converter.convert(lim.amount, lim.currency)
            base_amount = converted.amount if converted else None
            limit_reads.append(
                ExposureLimit(
                    id=lim.id,
                    source=lim.source,
                    amount=lim.amount,
                    currency=lim.currency,
                    valid_to=lim.valid_to,
                    base_amount=base_amount,
                    headroom=base_amount - total if base_amount is not None else None,
                    utilisation_pct=(
                        (total * HUNDRED / base_amount).quantize(Decimal("0.01"))
                        if base_amount
                        else None
                    ),
                )
            )
        status, binding = self._status(limit_reads, unconverted, total)
        order_amount = None
        if order is not None:
            value = next((o.total for o in orders if o.id == order.id), Decimal(0))
            converted = converter.convert(value, order.currency)
            order_amount = converted.amount if converted else None
        return ExposureRead(
            party_id=party.id,
            base_currency=base,
            as_of=on,
            open_orders=open_orders,
            shipped_not_invoiced=shipped_not_invoiced,
            unpaid_invoices=unpaid_invoices,
            total=total,
            unconverted=unconverted,
            unvalued_shipments=unvalued,
            limits=limit_reads,
            binding_limit_id=binding.id if binding else None,
            headroom=binding.headroom if binding else None,
            status=status,
            status_label=copy.EXPOSURE_STATUS_LABELS[status.value],
            order_id=order.id if order is not None else None,
            order_amount=order_amount,
        )

    @staticmethod
    def _status(
        limits: builtins.list[ExposureLimit],
        unconverted: builtins.list[ExposureAmount],
        total: Decimal,
    ) -> tuple[ExposureStatus, ExposureLimit | None]:
        if not limits:
            return ExposureStatus.NO_LIMIT, None
        if unconverted or any(lim.base_amount is None for lim in limits):
            return ExposureStatus.UNKNOWN, None
        binding = min(limits, key=lambda lim: lim.base_amount or Decimal(0))
        assert binding.base_amount is not None
        if total > binding.base_amount:
            return ExposureStatus.OVER_LIMIT, binding
        return ExposureStatus.WITHIN_LIMIT, binding

    async def _active_limits(self, party: Party, on: date) -> builtins.list[_Limit]:
        rows = await self._limits.active(party.id, on)
        if rows:
            return [
                _Limit(r.id, CreditLimitSource(r.source), r.amount, r.currency, r.valid_to)
                for r in rows
            ]
        # The older single field still counts while the party has no limit rows (ADR 0132 §1).
        if (
            party.credit_limit_amount is not None
            and party.credit_limit_currency is not None
            and not await self._limits.has_any(party.id)
        ):
            return [
                _Limit(
                    None,
                    CreditLimitSource.INTERNAL,
                    party.credit_limit_amount,
                    party.credit_limit_currency,
                    None,
                )
            ]
        return []

    # ================================================================ the check at confirmation

    async def check_confirmation(self, so: SalesOrder) -> SalesOrderCreditHold | None:
        """None when the order may be confirmed now; else the pending credit hold it waits on."""
        if so.customer_id in await self._entities.party_ids():
            return None  # inter-company (ADR 0130 §5)
        party = await self._parties.get(so.customer_id)
        assert party is not None
        exposure = await self._compute(party, so)
        if exposure.status in (ExposureStatus.NO_LIMIT, ExposureStatus.WITHIN_LIMIT):
            return None
        binding = next(
            (lim for lim in exposure.limits if lim.id == exposure.binding_limit_id), None
        )
        reason = (
            CreditHoldReason.FX_RATE_MISSING
            if exposure.status is ExposureStatus.UNKNOWN
            else CreditHoldReason.OVER_LIMIT
        )
        values: dict[str, Any] = {
            "reason": reason.value,
            "currency": exposure.base_currency,
            "order_amount": exposure.order_amount,
            "exposure_amount": exposure.total,
            "limit_amount": binding.base_amount if binding else None,
            "over_by": (
                exposure.total - binding.base_amount
                if binding and binding.base_amount is not None
                else None
            ),
            "limit_id": binding.id if binding else None,
            "snapshot": exposure.model_dump(mode="json"),
            "requested_by": self._ctx.actor_id,
            "requested_at": clock.now(),
        }
        hold = await self._holds.pending(so.id, lock=True)
        if hold is None:
            hold = await self._holds.add(
                SalesOrderCreditHold(
                    tenant_id=self._ctx.tenant_id,
                    sales_order_id=so.id,
                    party_id=so.customer_id,
                    status=CreditHoldStatus.PENDING.value,
                    **values,
                )
            )
        else:
            for field, value in values.items():
                setattr(hold, field, value)
            await self._holds.flush()
        summary_key = (
            "hold_fx_summary" if reason is CreditHoldReason.FX_RATE_MISSING else "hold_summary"
        )
        summary = copy.CREDIT[summary_key].format(ref=so.ref, currency=exposure.base_currency)
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SALES_ORDER,
            subject_id=so.id,
            summary=summary[:500],
            changes={"credit_hold": {"from": None, "to": CreditHoldStatus.PENDING.value}},
        )
        # Events never carry amounts (approvers open the order).
        await self._events.append(
            self._ctx,
            type="sales_order.credit_hold_requested",
            subject_type=SALES_ORDER,
            subject_id=so.id,
            payload={
                "ref": so.ref,
                "hold_id": str(hold.id),
                "status": CreditHoldStatus.PENDING.value,
                "reason": reason.value,
                "summary": summary,
            },
        )
        return hold

    async def decide(self, so: SalesOrder, data: CreditApprovalRequest) -> SalesOrderCreditHold:
        """A person approves or refuses the credit of a held order (ADR 0132 §4). The caller
        confirms the order when this returns an approved hold."""
        actor = self._actor
        assert actor is not None, "credit decisions need the caller"
        if Permission.APPROVALS_DECIDE not in actor.permissions:
            raise PermissionDeniedError(
                copy.CREDIT["cannot_decide"], details={"code": "credit_cannot_decide"}
            )
        hold = await self._holds.pending(so.id, lock=True)
        if hold is None:
            raise ConflictError(
                copy.CREDIT["not_requested"], details={"code": "credit_not_requested"}
            )
        if so.status not in CONFIRMABLE:
            raise ConflictError(
                copy.CREDIT["status"].format(status=so.status),
                details={"code": "credit_status", "status": so.status},
            )
        await self._ensure_may_decide(so, hold, actor)
        approve = data.decision is CreditDecision.APPROVE
        if approve:
            party = await self._parties.get(so.customer_id)
            assert party is not None
            exposure = await self._compute(party, so)
            hold.snapshot = exposure.model_dump(mode="json")
            hold.exposure_amount = exposure.total
        status = CreditHoldStatus.APPROVED if approve else CreditHoldStatus.REJECTED
        hold.status = status.value
        hold.decided_by = self._ctx.actor_id
        hold.decided_at = clock.now()
        hold.decision_note = data.note
        await self._holds.flush()
        summary = copy.CREDIT["approved_summary" if approve else "rejected_summary"].format(
            ref=so.ref
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.APPROVE if approve else AuditAction.REJECT,
            subject_type=SALES_ORDER,
            subject_id=so.id,
            summary=summary,
            changes={
                "credit_hold": {"from": CreditHoldStatus.PENDING.value, "to": status.value},
                "credit_hold_note": {"from": None, "to": data.note},
            },
        )
        await self._events.append(
            self._ctx,
            type=f"sales_order.credit_{status.value}",
            subject_type=SALES_ORDER,
            subject_id=so.id,
            payload={"ref": so.ref, "hold_id": str(hold.id), "status": status.value},
        )
        return hold

    async def _ensure_may_decide(
        self, so: SalesOrder, hold: SalesOrderCreditHold, actor: Actor
    ) -> None:
        """Owners always may. Anyone else: not the person who prepared the order or asked to
        confirm it, and an approval limit at least the order's total (ADR 0077 §5, 0087 §3)."""
        if actor.role is Role.OWNER:
            return
        me = self._ctx.actor_id
        if me is not None and me in {so.created_by, hold.requested_by}:
            raise PermissionDeniedError(copy.CREDIT["self"], details={"code": "credit_self"})
        limit = await self._approval_limit(actor)
        if limit is None:
            raise PermissionDeniedError(
                copy.CREDIT["no_limit"], details={"code": "no_approval_limit"}
            )
        amount, currency = limit
        value = await self._exposure.order_value(so.id)
        total = value
        if so.currency != currency:
            on = clock.now().date()
            rates = await self._fx_rates.around(
                [so.currency, currency], on=on, max_age_days=FX_MAX_AGE_DAYS
            )
            converted = Converter(
                [FxRate(r.base, r.quote, r.rate_date, r.rate, r.id) for r in rates], currency, on
            ).convert(total, so.currency)
            if converted is None:
                raise ConflictError(
                    copy.CREDIT["needs_rate"].format(base=so.currency, quote=currency),
                    details={"code": "fx_rate_missing"},
                )
            total = converted.amount
        if total > amount:
            raise PermissionDeniedError(
                copy.CREDIT["over_limit"].format(
                    amount=f"{so.currency} {value:,}", limit=f"{currency} {amount:,}"
                ),
                details={"code": "above_approval_limit"},
            )

    async def _approval_limit(self, actor: Actor) -> tuple[Decimal, str] | None:
        """The member's own limit, else their role's from the approval-limit settings."""
        if actor.membership_id is not None:
            member = await self._memberships.get(actor.membership_id)
            if (
                member is not None
                and member.approval_limit_amount is not None
                and member.approval_limit_currency is not None
            ):
                return member.approval_limit_amount, member.approval_limit_currency
        settings = await self._approval_limits.current()
        for row in settings.role_limits if settings is not None else []:
            if str(row.get("role")) == actor.role.value and row.get("amount") is not None:
                return Decimal(str(row["amount"])), str(row["currency"])
        return None

    # ================================================================ reads

    async def latest_hold(self, so: SalesOrder) -> SalesOrderCreditHold | None:
        hold = await self._holds.latest(so.id)
        # Retain the historical request without treating it as a human decision.
        # Once the order leaves the confirmation flow no approval can be pending.
        if (
            hold is not None
            and hold.status == CreditHoldStatus.PENDING.value
            and so.status not in CONFIRMABLE
        ):
            return None
        return hold

    def hold_read(self, hold: SalesOrderCreditHold) -> CreditHoldRead:
        visible = self.amounts_visible
        return CreditHoldRead(
            id=hold.id,
            status=CreditHoldStatus(hold.status),
            status_label=copy.CREDIT_HOLD_LABELS[hold.status],
            reason=CreditHoldReason(hold.reason),
            currency=hold.currency,
            order_amount=hold.order_amount if visible else None,
            exposure_amount=hold.exposure_amount if visible else None,
            limit_amount=hold.limit_amount if visible else None,
            over_by=hold.over_by if visible else None,
            limit_id=hold.limit_id,
            amounts_visible=visible,
            requested_by=hold.requested_by,
            requested_at=hold.requested_at,
            decided_by=hold.decided_by,
            decided_at=hold.decided_at,
            decision_note=hold.decision_note,
        )

    # ================================================================ helpers

    async def _party(self, party_id: uuid.UUID, *, write: bool = False) -> Party:
        party = await self._parties.get(party_id)
        if party is None:
            raise NotFoundError("Party not found.", context={"party_id": str(party_id)})
        if write:
            if party.merged_into_id is not None:
                raise ConflictError(
                    copy.PARTY_MERGE["merged"],
                    details={"code": "party_merged", "merged_into_id": str(party.merged_into_id)},
                )
            ensure_not_archived(party.archived_at)
        return party

    async def _require_limit(
        self, party_id: uuid.UUID, limit_id: uuid.UUID, *, lock: bool = False
    ) -> PartyCreditLimit:
        row = await self._limits.get_for_party(party_id, limit_id, lock=lock)
        if row is None:
            raise NotFoundError(copy.CREDIT["not_found"], context={"id": str(limit_id)})
        return row

    async def _check_overlap(
        self,
        party_id: uuid.UUID,
        source: str,
        valid_from: date | None,
        valid_to: date | None,
        exclude: uuid.UUID | None,
    ) -> None:
        if await self._limits.overlapping(party_id, source, valid_from, valid_to, exclude=exclude):
            raise ConflictError(
                copy.CREDIT["overlap"].format(
                    source=copy.CREDIT_SOURCE_LABELS.get(source, source).lower()
                ),
                details={"code": "credit_limit_overlap"},
            )

    @staticmethod
    def _limit_read(row: PartyCreditLimit, on: date) -> CreditLimitRead:
        read = CreditLimitRead.model_validate(row)
        read.source_label = copy.CREDIT_SOURCE_LABELS.get(row.source, row.source)
        read.state = limit_state(row, on)
        return read

    async def _log_limit(
        self,
        party: Party,
        row: PartyCreditLimit,
        summary: str,
        event: str,
        changes: dict[str, Any],
    ) -> None:
        # On the party's history, like its contacts and addresses (ADR 0075 §6).
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=PARTY,
            subject_id=party.id,
            summary=summary[:500],
            changes=changes,
        )
        await self._events.append(
            self._ctx,
            type=event,
            subject_type=PARTY,
            subject_id=party.id,
            payload={"credit_limit_id": str(row.id), "source": row.source},
        )
