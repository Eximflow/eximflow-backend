"""AI usage meters and allowances (ADR 0214, ADR 0210 §9).

- `UsageMeter` records one metered event **inside the caller's tenant transaction**, so the count
  commits or rolls back with the work it counts. It is idempotent: the same key is counted once,
  however often a task is redelivered (an advisory lock per key, then a look-up). The period's
  monthly row is updated under a row lock in the same transaction, which makes the overage exact
  and lets allowance checks read one row. At 80% and 100% of an allowance it appends one notice
  event per period (`ai_usage.allowance_warning` / `ai_usage.allowance_exhausted`).
- `record_usage` does the same in a short transaction of its own (callers without one).
- `AIUsageService` serves `GET /ai/usage`, its CSV export and the workspace's choice of what
  happens at 100% (`pause` or `continue`); `set_allowance` is for plans (billing, ops script).
- `AIUsageRollup` reconciles each month from its events (nightly) and adds the internal model
  cost from `ai_runs` for margin reporting. The cost is never shown to the workspace.

Events carry ids, counts and run ids; never message text, document content or names.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal

from app.clients.queue.base import TaskQueue
from app.core import clock, copy
from app.core.ai_usage import (
    KEY_MAX,
    METERS,
    WARN_RATIO,
    ZERO,
    AllowanceBehaviour,
    AllowanceStatus,
    Meter,
    allowance_status,
    features_paused_by,
    format_period,
    is_paused,
    key_meter,
    normalize_quantity,
    overage_for,
    parse_period,
    percent_used,
    period_bounds,
    period_of,
    shift_period,
)
from app.core.constants import ActorType, AuditAction
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.platform_ops_constants import PLATFORM_TENANT_ID
from app.core.shadow import current_shadow
from app.core.tenancy import TenantContext
from app.core.usage_limits import EffectiveAllowance
from app.db.session import DbSession, SessionMaker, system_session, tenant_session
from app.models.ai_usage import AIUsageAllowance, AIUsageEvent, AIUsageMonthly
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.ai_credits import AICreditRepository
from app.repositories.ai_usage import AIUsageRepository
from app.repositories.maintenance import MaintenanceRepository
from app.repositories.usage_limits import UsageLimitRepository, effective_allowances
from app.schemas.ai_usage import (
    AIUsageMeterRead,
    AIUsageRead,
    RollupReport,
    UsageExport,
    UsageRecorded,
)
from app.services.ai_credit_service import CreditLedger

log = get_logger("ai_usage")

SUBJECT = "ai_usage"
WARNING_EVENT = "ai_usage.allowance_warning"
EXHAUSTED_EVENT = "ai_usage.allowance_exhausted"
ROLLUP_TENANT_TASK = "eximflow.ai_usage.rollup_tenant"
EXPORT_MAX_ROWS = 100_000
CSV_MEDIA = "text/csv; charset=utf-8"
EXPORT_COLUMNS = (
    "occurred_at_utc",
    "period",
    "meter",
    "unit",
    "quantity",
    "overage_quantity",
    "feature",
    "subject_type",
    "subject_id",
)


def _q(value: Decimal) -> str:
    """A quantity for display: no trailing zeros, never exponent notation."""
    return format(value.normalize(), "f")


def _system(ctx: TenantContext) -> TenantContext:
    """Notices are the system's, not the actor's: a person asking Purser is still told."""
    return TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)


async def effective_allowance(
    repo: AIUsageRepository, limits: UsageLimitRepository | None, meter: Meter
) -> EffectiveAllowance:
    return (await effective_allowances(limits, await repo.allowances()))[meter]


# ---------------------------------------------------------------- recording


class UsageMeter:
    """`UsageMeter.on(ctx, session).record(meter, quantity, idempotency_key, …)`.

    Call it in the transaction that finishes the counted work. Keys are built with
    `app.core.ai_usage.usage_key` from ids only (`<meter>:<what>:<id>`); see
    `app/services/ai_usage_emitters.py` for the conventions of every meter."""

    def __init__(
        self,
        ctx: TenantContext,
        repo: AIUsageRepository,
        events: EventRepository,
        ledger: CreditLedger | None = None,
        limits: UsageLimitRepository | None = None,
    ) -> None:
        self._ctx = ctx
        self._repo = repo
        self._events = events
        # Operator limits (#717, ADR 0763): None = only the allowance rows count.
        self._limits = limits
        # The AI credit ledger (ADR 0702): each recorded event is debited in this transaction.
        self._ledger = ledger

    @classmethod
    def on(cls, ctx: TenantContext, session: DbSession) -> UsageMeter:
        events = EventRepository(session)
        ledger = CreditLedger(ctx, AICreditRepository(session), events, AuditRepository(session))
        return cls(ctx, AIUsageRepository(session), events, ledger, UsageLimitRepository(session))

    async def period(self, at: datetime | None = None) -> date:
        """The workspace's usage period for an instant (now by default)."""
        return period_of(at or clock.now(), await self._repo.time_zone(self._ctx.tenant_id))

    async def record(
        self,
        meter: Meter,
        quantity: Decimal | int,
        idempotency_key: str,
        *,
        feature: str | None = None,
        subject_type: str | None = None,
        subject_id: uuid.UUID | None = None,
        ai_run_ids: Sequence[uuid.UUID] = (),
        occurred_at: datetime | None = None,
    ) -> UsageRecorded:
        qty = normalize_quantity(meter, quantity)
        if key_meter(idempotency_key) is not meter or len(idempotency_key) > KEY_MAX:
            raise ValueError(f"usage key must start with '{meter.value}:' (usage_key builds one)")
        if (scope := current_shadow()) is not None:
            # Shadow work is never billable (ADR 0210 §9, ADR 0212): it records nothing, uses
            # no allowance and sends no notice.
            log.info("ai_usage_skipped_shadow", meter=meter.value, job=scope.job.value)
            return UsageRecorded(
                meter=meter,
                idempotency_key=idempotency_key,
                duplicate=False,
                period=(occurred_at or clock.now()).date(),
                quantity=ZERO,
                overage=ZERO,
                used=ZERO,
                included=None,
                shadow=True,
            )
        tenant_id = self._ctx.tenant_id
        if tenant_id == PLATFORM_TENANT_ID:
            # --- #169: platform runs (regulatory watch) are never billable (ADR 0210 §9, ADR 0269
            # §6): nothing is metered, no allowance or credit is used.
            log.info("ai_usage_skipped_platform", meter=meter.value)
            return UsageRecorded(
                meter=meter,
                idempotency_key=idempotency_key,
                duplicate=False,
                period=(occurred_at or clock.now()).date(),
                quantity=ZERO,
                overage=ZERO,
                used=ZERO,
                included=None,
            )
        await self._repo.lock_key(tenant_id, idempotency_key)
        seen = await self._repo.by_key(idempotency_key)
        if seen is not None:
            log.info("ai_usage_duplicate", meter=meter.value, key=idempotency_key)
            return UsageRecorded(
                meter=meter,
                idempotency_key=idempotency_key,
                duplicate=True,
                period=seen.period,
                quantity=seen.quantity,
                overage=seen.overage_quantity,
                used=ZERO,
                included=None,
                event_id=seen.id,
            )
        at = occurred_at or clock.now()
        period = period_of(at, await self._repo.time_zone(tenant_id))
        monthly = await self._repo.monthly_for_update(tenant_id, period, meter)
        allowance = await effective_allowance(self._repo, self._limits, meter)
        included = allowance.included
        before = monthly.quantity
        over = overage_for(before, qty, included)
        event = await self._repo.add_event(
            AIUsageEvent(
                tenant_id=tenant_id,
                occurred_at=at,
                period=period,
                meter=meter.value,
                unit=METERS[meter].unit.value,
                quantity=qty,
                overage_quantity=over,
                feature=feature,
                subject_type=subject_type,
                subject_id=subject_id,
                ai_run_ids=list(dict.fromkeys(ai_run_ids)),
                idempotency_key=idempotency_key,
                actor_type=self._ctx.actor_type.value,
            )
        )
        monthly.quantity = before + qty
        monthly.overage_quantity = monthly.overage_quantity + over
        monthly.events = monthly.events + 1
        warned, exhausted = await self._notices(monthly, allowance)
        # The account lock is taken after the key lock and the monthly row (ADR 0702).
        debit = await self._ledger.debit_usage(event) if self._ledger is not None else None
        await self._repo.flush()
        return UsageRecorded(
            meter=meter,
            idempotency_key=idempotency_key,
            duplicate=False,
            period=period,
            quantity=qty,
            overage=over,
            used=monthly.quantity,
            included=included,
            event_id=event.id,
            warned=warned,
            exhausted=exhausted,
            credits=debit.charged if debit is not None else ZERO,
        )

    async def _notices(
        self,
        monthly: AIUsageMonthly,
        allowance: EffectiveAllowance,
    ) -> tuple[bool, bool]:
        """The 80% and 100% notices, each once per period and meter. A meter with no allowance,
        or an allowance of zero, has nothing to warn about."""
        included = allowance.included
        if included is None or included <= ZERO:
            return False, False
        used = monthly.quantity
        now = clock.now()
        if used >= included and monthly.exhausted_at is None:
            monthly.exhausted_at = now
            monthly.warned_at = monthly.warned_at or now
            await self._notice(EXHAUSTED_EVENT, monthly, allowance, included)
            return False, True
        if used >= included * WARN_RATIO and monthly.warned_at is None:
            monthly.warned_at = now
            await self._notice(WARNING_EVENT, monthly, allowance, included)
            return True, False
        return False, False

    async def _notice(
        self,
        type_: str,
        monthly: AIUsageMonthly,
        allowance: EffectiveAllowance,
        included: Decimal,
    ) -> None:
        meter = Meter(monthly.meter)
        await self._events.append(
            _system(self._ctx),
            type=type_,
            subject_type=SUBJECT,
            subject_id=monthly.id,
            payload={
                "meter": meter.value,
                "period": format_period(monthly.period),
                "used": _q(monthly.quantity),
                "included": _q(included),
                "unit": METERS[meter].unit.value,
                "behaviour": allowance.behaviour.value,
                "percent": percent_used(monthly.quantity, included),
            },
        )
        log.info("ai_usage_notice", type=type_, meter=meter.value)


async def record_usage(
    ctx: TenantContext,
    sessions: SessionMaker,
    meter: Meter,
    quantity: Decimal | int,
    idempotency_key: str,
    **kw: object,
) -> UsageRecorded:
    """`UsageMeter.record` in a short tenant transaction of its own (commits on return)."""
    async with tenant_session(ctx, sessions) as session:
        return await UsageMeter.on(ctx, session).record(
            meter,
            quantity,
            idempotency_key,
            **kw,  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- the usage screen


def _meter(key: str) -> Meter:
    if key not in Meter._value2member_map_:
        raise NotFoundError(
            copy.AI_USAGE["unknown_meter"].format(meter=key[:40]),
            details={"code": "ai_usage_meter_unknown"},
        )
    return Meter(key)


class AIUsageService:
    def __init__(
        self,
        ctx: TenantContext,
        repo: AIUsageRepository,
        audit: AuditRepository,
        events: EventRepository,
        limits: UsageLimitRepository | None = None,
    ) -> None:
        self._ctx = ctx
        self._repo = repo
        self._audit = audit
        self._events = events
        self._limits = limits

    async def _period(self, text: str | None) -> tuple[date, str, bool]:
        zone = await self._repo.time_zone(self._ctx.tenant_id)
        current = period_of(clock.now(), zone)
        if text is None:
            return current, zone, True
        try:
            period = parse_period(text)
        except ValueError as exc:
            raise BadRequestError(
                copy.AI_USAGE["bad_period"], details={"code": "ai_usage_bad_period"}
            ) from exc
        return period, zone, period == current

    async def overview(self, period: str | None = None) -> AIUsageRead:
        """Every meter's usage for the period against its allowance. With no usage (AI off,
        or a quiet month) every meter reads zero."""
        when, zone, current = await self._period(period)
        start, end = period_bounds(when, zone)
        rows = {r.meter: r for r in await self._repo.monthly(when)}
        allowances = await effective_allowances(self._limits, await self._repo.allowances())
        meters: list[AIUsageMeterRead] = []
        paused: list[Meter] = []
        for meter, spec in METERS.items():
            row = rows.get(meter.value)
            allowance = allowances[meter]
            used = row.quantity if row is not None else ZERO
            included = allowance.included
            behaviour = allowance.behaviour
            status = allowance_status(used, included)
            stopped = current and is_paused(used, included, behaviour)
            if stopped:
                paused.append(meter)
            meters.append(
                AIUsageMeterRead(
                    meter=meter,
                    name=copy.AI_USAGE_METER_NAMES[meter.value],
                    description=copy.AI_USAGE_METER_DESCRIPTIONS[meter.value],
                    unit=spec.unit,
                    unit_label=copy.AI_USAGE_UNITS[spec.unit.value][1],
                    used=used,
                    included=included,
                    remaining=max(ZERO, included - used) if included is not None else None,
                    overage=row.overage_quantity if row is not None else ZERO,
                    percent_used=percent_used(used, included),
                    status=status,
                    status_label=copy.AI_USAGE_STATUS_LABELS[status.value],
                    behaviour=behaviour,
                    behaviour_label=copy.AI_USAGE_BEHAVIOUR_LABELS[behaviour.value],
                    paused=stopped,
                    pauses=list(spec.pauses),
                    events=row.events if row is not None else 0,
                    locked=allowance.locked,
                )
            )
        return AIUsageRead(
            period=format_period(when),
            period_start=start,
            period_end=end,
            time_zone=zone,
            current=current,
            meters=meters,
            paused_features=sorted(features_paused_by(paused)),
        )

    async def export(self, period: str | None = None, meter: str | None = None) -> UsageExport:
        """The period's usage events as CSV (ids and counts only; formula-safe by content)."""
        when, _zone, _current = await self._period(period)
        only = _meter(meter) if meter is not None else None
        rows = await self._repo.count_events(when, only)
        if rows > EXPORT_MAX_ROWS:
            raise ConflictError(
                copy.AI_USAGE["export_too_large"].format(rows=rows, limit=EXPORT_MAX_ROWS),
                details={"code": "ai_usage_export_too_large", "rows": rows},
            )
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow(EXPORT_COLUMNS)
        for e in await self._repo.events(when, only, limit=EXPORT_MAX_ROWS):
            writer.writerow(
                [
                    e.occurred_at.isoformat(),
                    format_period(e.period),
                    e.meter,
                    e.unit,
                    _q(e.quantity),
                    _q(e.overage_quantity),
                    e.feature or "",
                    e.subject_type or "",
                    str(e.subject_id) if e.subject_id else "",
                ]
            )
        name = f"ai-usage-{format_period(when)}" + (f"-{only.value}" if only else "") + ".csv"
        return UsageExport(name, CSV_MEDIA, out.getvalue().encode("utf-8"), rows)

    async def set_behaviour(self, meter_key: str, behaviour: AllowanceBehaviour) -> AIUsageRead:
        """The workspace chooses what happens at 100%: `pause` (default) or `continue`."""
        meter = _meter(meter_key)
        if (await effective_allowance(self._repo, self._limits, meter)).locked:
            raise ConflictError(
                copy.AI_USAGE["allowance_locked"], details={"code": "allowance_locked"}
            )
        row = await self._repo.allowance(meter, lock=True)
        before = AllowanceBehaviour(row.behaviour) if row is not None else AllowanceBehaviour.PAUSE
        if row is None:
            row = await self._repo.add_allowance(
                AIUsageAllowance(
                    tenant_id=self._ctx.tenant_id,
                    meter=meter.value,
                    included_quantity=None,
                    behaviour=behaviour.value,
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
        elif before is not behaviour:
            row.behaviour = behaviour.value
            row.updated_by = self._ctx.actor_id
            await self._repo.flush()
        if before is not behaviour:
            line = copy.AI_USAGE["behaviour_changed"].format(
                meter=copy.AI_USAGE_METER_NAMES[meter.value],
                behaviour=copy.AI_USAGE_BEHAVIOUR_LABELS[behaviour.value].lower(),
            )
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE.value,
                subject_type="ai_usage_allowance",
                subject_id=row.id,
                summary=line[:500],
                changes={"behaviour": {"from": before.value, "to": behaviour.value}},
            )
            await self._events.append(
                self._ctx,
                type="ai_usage.allowance_changed",
                subject_type="ai_usage_allowance",
                subject_id=row.id,
                payload={"meter": meter.value, "behaviour": behaviour.value, "line": line},
            )
            log.info("ai_usage_behaviour_changed", meter=meter.value, behaviour=behaviour.value)
        return await self.overview()

    async def set_allowance(
        self,
        meter: Meter,
        included: Decimal | None,
        *,
        behaviour: AllowanceBehaviour | None = None,
    ) -> AIUsageMeterRead:
        """What the plan includes per period (billing and `scripts/ai_allowances.py`; never a
        workspace endpoint). The current period's notices are re-armed when the new allowance
        puts usage back under their thresholds."""
        if included is not None and (not included.is_finite() or included < ZERO):
            raise BadRequestError("An allowance is zero or more.")
        row = await self._repo.allowance(meter, lock=True)
        if row is None:
            row = await self._repo.add_allowance(
                AIUsageAllowance(
                    tenant_id=self._ctx.tenant_id,
                    meter=meter.value,
                    included_quantity=included,
                    behaviour=(behaviour or AllowanceBehaviour.PAUSE).value,
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
            changes: dict[str, object] = {"included_quantity": {"from": None, "to": _str(included)}}
        else:
            changes = {
                "included_quantity": {"from": _str(row.included_quantity), "to": _str(included)}
            }
            row.included_quantity = included
            if behaviour is not None:
                changes["behaviour"] = {"from": row.behaviour, "to": behaviour.value}
                row.behaviour = behaviour.value
            row.updated_by = self._ctx.actor_id
            await self._repo.flush()
        current = await self._repo.monthly_row(
            period_of(clock.now(), await self._repo.time_zone(self._ctx.tenant_id)), meter
        )
        if current is not None:
            status = allowance_status(current.quantity, included)
            if status in (AllowanceStatus.NO_ALLOWANCE, AllowanceStatus.WITHIN):
                current.warned_at = None
            if status is not AllowanceStatus.EXHAUSTED:
                current.exhausted_at = None
            await self._repo.flush()
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE.value,
            subject_type="ai_usage_allowance",
            subject_id=row.id,
            summary=f"{copy.AI_USAGE_METER_NAMES[meter.value]}: allowance set"[:500],
            changes=changes,
        )
        view = await self.overview()
        return next(m for m in view.meters if m.meter is meter)


def _str(value: Decimal | None) -> str | None:
    return _q(value) if value is not None else None


# ---------------------------------------------------------------- nightly rollup


class AIUsageRollup:
    """Rebuilds each month's totals from its events and adds the internal cost (`ai_runs`).
    The running totals are kept in step by `UsageMeter`; a difference means something wrote
    around it and is logged and repaired. Safe alongside live recording: each monthly row is
    locked before its events are summed."""

    def __init__(self, sessions: SessionMaker, *, max_tenants: int = 5000) -> None:
        self._sessions = sessions
        self._max_tenants = max_tenants

    async def fan_out(self, queue: TaskQueue) -> int:
        async with system_session(self._sessions) as s:
            tenants = await MaintenanceRepository(s).active_tenant_ids(limit=self._max_tenants)
        for tenant_id in tenants:
            ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
            await queue.enqueue(ROLLUP_TENANT_TASK, ctx, {})
        return len(tenants)

    async def rollup_tenant(
        self, ctx: TenantContext, *, now: datetime | None = None, months_back: int = 1
    ) -> RollupReport:
        """This period and the `months_back` before it (late events, a month just closed)."""
        at = now or clock.now()
        rows = drifted = 0
        async with tenant_session(ctx, self._sessions) as session:
            repo = AIUsageRepository(session)
            since = shift_period(period_of(at, await repo.time_zone(ctx.tenant_id)), -months_back)
            for period, meter_key in await repo.periods_since(since):
                meter = Meter(meter_key)
                row = await repo.monthly_for_update(ctx.tenant_id, period, meter)
                totals = await repo.totals_from_events(period, meter)
                if (row.quantity, row.overage_quantity, row.events) != (
                    totals.quantity,
                    totals.overage_quantity,
                    totals.events,
                ):
                    drifted += 1
                    log.warning(
                        "ai_usage_rollup_drift",
                        meter=meter.value,
                        period=format_period(period),
                        running=str(row.quantity),
                        events=str(totals.quantity),
                    )
                await repo.set_totals(row, totals, at=at)
                rows += 1
        return RollupReport(rows=rows, drifted=drifted)
