"""The AI credit ledger (ADR 0702).

`CreditLedger.on(ctx, session)` works inside the caller's tenant transaction:

- `debit_usage` is called by `UsageMeter.record` for every recorded usage event, so the debit
  commits or rolls back with the usage it pays for. A workspace with no account is not metered;
  free features (onboarding import) and shadow work (never recorded) debit nothing. The balance
  never goes below zero: what it cannot cover is recorded as `unfunded` on the same entry.
- `credit` posts grants, top-ups and adjustments; `expire` lapses the cycle's unused credits.

Every balance change locks the account row (after `UsageMeter`'s key lock, never before). Every
entry has a `source_key`, unique per workspace: the same key twice writes nothing new. Usage
debits get no audit row or event of their own (the usage event is the trail); grants, top-ups,
adjustments and expiry each write one audit row and one event. The low (the credit policy's low
line, 20% by default, #741) and exhausted (0) notices go out once per cycle / once until the
balance goes above 0 again. When the workspace's credit policy keeps AI working at 0
(`continue_and_alert`, the default), the exhausted notice also emails the support inbox through
the outbox, once per exhaustion (`armed_at`, #709); members are told only in `pause` mode. A
debit that takes the cycle's usage to the runaway cap (ADR 0760 §5) emails the support inbox once
per cycle, in either mode (#709).

Entries, events and audit rows carry ids, meters, quantities, amounts and operator-typed
reasons only; never customer content.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core import clock, copy
from app.core.ai_credit_policy import CreditPolicy, over_cap, runaway_cap
from app.core.ai_credits import (
    CREDIT_PLACES,
    FREE_FEATURES,
    MAX_CREDIT,
    ZERO,
    CreditEntryKind,
    apply_debit,
    debit_for,
    percent_left,
)
from app.core.ai_usage import Meter
from app.core.constants import ActorType, AuditAction
from app.core.exceptions import BadRequestError, ConflictError
from app.core.logging import get_logger
from app.core.record_constants import SUPPORT_EMAIL_KIND
from app.core.tenancy import TenantContext
from app.db.session import DbSession
from app.models.ai_credits import AICreditAccount, AICreditEntry
from app.models.ai_usage import AIUsageEvent
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.ai_credits import AICreditRepository
from app.repositories.identity import TenantRepository
from app.repositories.reliability import OutboxRepository
from app.schemas.ai_credits import CreditDebit
from app.services.ai_credit_policy_service import load_effective_policy

log = get_logger("ai_credits")

SUBJECT = "ai_credit_account"
GRANTED_EVENT = "ai_credits.granted"
TOPPED_UP_EVENT = "ai_credits.topped_up"
ADJUSTED_EVENT = "ai_credits.adjusted"
EXPIRED_EVENT = "ai_credits.expired"
LOW_EVENT = "ai_credits.low"
EXHAUSTED_EVENT = "ai_credits.exhausted"

CREDIT_EVENTS = {
    CreditEntryKind.GRANT: GRANTED_EVENT,
    CreditEntryKind.TOP_UP: TOPPED_UP_EVENT,
    CreditEntryKind.ADJUSTMENT: ADJUSTED_EVENT,
}
SYSTEM_LABEL = "system"


def exhausted_alert_key(account_id: uuid.UUID, armed_at: datetime) -> str:
    """The support alert's outbox key (#709): one email per exhaustion of one account."""
    return f"ai-credits-exhausted:{account_id}:{armed_at.isoformat()}"


def cap_alert_key(account_id: uuid.UUID, cycle_started_at: datetime) -> str:
    """The runaway-cap alert's outbox key (#709): one email per account per cycle."""
    return f"ai-credits-cap:{account_id}:{cycle_started_at.isoformat()}"


def usage_source_key(idempotency_key: str) -> str:
    return f"usage:{idempotency_key}"


def _q(value: Decimal) -> str:
    """An amount for payloads: no trailing zeros, never exponent notation."""
    return format(value.normalize(), "f")


def _shown(value: Decimal) -> str:
    """An amount for people: thousands separators, no trailing zeros."""
    return format(value.normalize(), ",f")


def _system(ctx: TenantContext) -> TenantContext:
    """Notices are the system's, not the actor's: a person whose question used the last credit
    is still told."""
    return TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)


def _invalid_amount() -> BadRequestError:
    return BadRequestError(
        copy.AI_CREDITS["amount_invalid"], details={"code": "credit_amount_invalid"}
    )


def _checked_amount(kind: CreditEntryKind, amount: Decimal) -> Decimal:
    """Grants and top-ups: more than 0 and at most 1,000,000; adjustments: not 0 and at most
    1,000,000 either way. At most 4 decimal places."""
    try:
        if not amount.is_finite() or amount != amount.quantize(CREDIT_PLACES):
            raise _invalid_amount()
    except InvalidOperation as exc:
        raise _invalid_amount() from exc
    if kind in (CreditEntryKind.GRANT, CreditEntryKind.TOP_UP):
        ok = ZERO < amount <= MAX_CREDIT
    else:
        ok = amount != ZERO and abs(amount) <= MAX_CREDIT
    if not ok:
        raise _invalid_amount()
    return amount.quantize(CREDIT_PLACES)


class CreditLedger:
    """`CreditLedger.on(ctx, session)`: the workspace's credit account and ledger."""

    def __init__(
        self,
        ctx: TenantContext,
        repo: AICreditRepository,
        events: EventRepository,
        audit: AuditRepository,
    ) -> None:
        self._ctx = ctx
        self._repo = repo
        self._events = events
        self._audit = audit
        # The workspace's credit policy (#741), read at most once per instance and only when a
        # balance change has to be compared with the low line.
        self._policy: CreditPolicy | None = None

    async def _effective_policy(self) -> CreditPolicy:
        if self._policy is None:
            self._policy = await load_effective_policy(self._repo.db)
        return self._policy

    async def _low_ratio(self) -> Decimal:
        return (await self._effective_policy()).low_ratio

    @classmethod
    def on(cls, ctx: TenantContext, session: DbSession) -> CreditLedger:
        return cls(
            ctx, AICreditRepository(session), EventRepository(session), AuditRepository(session)
        )

    # ------------------------------------------------------------ usage

    async def debit_usage(self, event: AIUsageEvent) -> CreditDebit | None:
        """Debit one recorded usage event at the rate in force when it occurred. None when the
        workspace is not on credits, the feature is free, or the rate makes it cost nothing."""
        if event.feature in FREE_FEATURES:
            return None
        account = await self._repo.account(lock=True)
        if account is None:
            return None
        source_key = usage_source_key(event.idempotency_key)
        seen = await self._repo.entry_by_key(source_key)
        if seen is not None:
            return CreditDebit(
                entry_id=seen.id,
                charged=-seen.amount,
                unfunded=seen.unfunded,
                balance_after=seen.balance_after,
                duplicate=True,
            )
        meter = Meter(event.meter)
        rate = await self._repo.rate_at(meter, event.occurred_at)
        rate = rate if rate is not None else ZERO
        cost = debit_for(event.quantity, rate)
        if cost <= ZERO:
            return None
        charged, unfunded, after = apply_debit(account.balance, cost)
        entry = await self._repo.add_entry(
            AICreditEntry(
                tenant_id=self._ctx.tenant_id,
                kind=CreditEntryKind.USAGE.value,
                # Cycle starts use the application clock. PostgreSQL now() is the transaction
                # start and can precede the grant even when this debit posts afterwards.
                created_at=clock.now(),
                amount=-charged,
                balance_after=after,
                unfunded=unfunded,
                meter=meter.value,
                quantity=event.quantity,
                credits_per_unit=rate,
                feature=event.feature,
                usage_event_id=event.id,
                source_key=source_key,
                actor_type=self._ctx.actor_type.value,
                actor_id=self._ctx.actor_id,
            )
        )
        account.balance = after
        low, exhausted = await self._notices(account, unfunded)
        await self._repo.flush()
        await self._cap_alert(account)
        return CreditDebit(
            entry_id=entry.id,
            charged=charged,
            unfunded=unfunded,
            balance_after=after,
            low=low,
            exhausted=exhausted,
        )

    async def _notices(self, account: AICreditAccount, unfunded: Decimal) -> tuple[bool, bool]:
        balance, credited = account.balance, account.cycle_credited
        now = clock.now()
        if balance <= ZERO:
            if account.exhausted_at is not None:
                return False, False
            account.exhausted_at = now
            # Straight past the low line: the exhausted notice says it all.
            account.low_notified_at = account.low_notified_at or now
            await self._notice(
                EXHAUSTED_EVENT,
                account,
                {
                    "balance": "0",
                    # When this exhaustion armed: the notice key, so a later one in the same
                    # cycle (after a top-up) is told again.
                    "armed_at": now.isoformat(),
                    "cycle_credited": _q(credited),
                    "cycle_started_at": account.cycle_started_at.isoformat(),
                    "unfunded": _q(unfunded),
                },
            )
            if not (await self._effective_policy()).pauses_at_zero:
                await self._alert_support(account, armed_at=now)
            return False, True
        if (
            credited > ZERO
            and account.low_notified_at is None
            and balance <= credited * await self._low_ratio()
        ):
            account.low_notified_at = now
            await self._notice(
                LOW_EVENT,
                account,
                {
                    "balance": _q(balance),
                    "armed_at": now.isoformat(),
                    "cycle_credited": _q(credited),
                    "cycle_started_at": account.cycle_started_at.isoformat(),
                    "percent_left": percent_left(balance, credited),
                },
            )
            return True, False
        return False, False

    async def _cap_alert(self, account: AICreditAccount) -> None:
        """#709: this debit took the cycle's usage (charged + unfunded) to the runaway cap
        (ADR 0760 §5): email the support inbox once per cycle, in either at-zero mode (the cap is
        always on). No cap (no grant and nothing credited): nothing to read. Usage stops at the
        cap (`credit_pause`), so few debits ever see it reached; the outbox key keeps one."""
        policy = await self._effective_policy()
        cap = runaway_cap(policy, account.cycle_credited)
        if cap is None:
            return
        used = await self._repo.cycle_usage(account.cycle_started_at)
        if not over_cap(used, policy, account.cycle_credited):
            return
        workspace = await self._workspace_name(account)
        now = clock.now()
        await OutboxRepository(self._repo.db).enqueue(
            tenant_id=self._ctx.tenant_id,
            kind=SUPPORT_EMAIL_KIND,
            payload={
                "subject": copy.AI_CREDIT_ALERTS["cap_subject"].format(workspace=workspace)[:200],
                "body_text": copy.AI_CREDIT_ALERTS["cap_body"].format(
                    workspace=workspace,
                    tenant_id=self._ctx.tenant_id,
                    used=_shown(used),
                    cap=_shown(cap),
                    multiple=_shown(policy.runaway_multiple),
                    grant=_shown(policy.monthly_grant),
                    cycle_credited=_shown(account.cycle_credited),
                    cycle_started_at=account.cycle_started_at.isoformat(),
                ),
                "summary": copy.AI_CREDIT_ALERTS["cap_summary"].format(workspace=workspace)[:200],
            },
            idempotency_key=cap_alert_key(account.id, account.cycle_started_at),
            now=now,
            subject_type=SUBJECT,
            subject_id=account.id,
        )
        log.info("ai_credits_support_alert", type="cap_reached")

    async def _workspace_name(self, account: AICreditAccount) -> str:
        tenant = await TenantRepository(self._repo.db).get(self._ctx.tenant_id)
        return " ".join(tenant.name.split()) if tenant is not None else str(account.tenant_id)

    async def _alert_support(self, account: AICreditAccount, *, armed_at: datetime) -> None:
        """#709: AI keeps working at 0 (`continue_and_alert`), so the platform's support inbox
        is told instead of the members: once per exhaustion (`armed_at`), in this transaction.
        Ids, amounts and the workspace's name only."""
        workspace = await self._workspace_name(account)
        await OutboxRepository(self._repo.db).enqueue(
            tenant_id=self._ctx.tenant_id,
            kind=SUPPORT_EMAIL_KIND,
            payload={
                "subject": copy.AI_CREDIT_ALERTS["exhausted_subject"].format(workspace=workspace)[
                    :200
                ],
                "body_text": copy.AI_CREDIT_ALERTS["exhausted_body"].format(
                    workspace=workspace,
                    tenant_id=self._ctx.tenant_id,
                    cycle_credited=_shown(account.cycle_credited),
                    cycle_started_at=account.cycle_started_at.isoformat(),
                    armed_at=armed_at.isoformat(),
                ),
                "summary": copy.AI_CREDIT_ALERTS["exhausted_summary"].format(workspace=workspace)[
                    :200
                ],
            },
            idempotency_key=exhausted_alert_key(account.id, armed_at),
            now=armed_at,
            subject_type=SUBJECT,
            subject_id=account.id,
        )
        log.info("ai_credits_support_alert", type=EXHAUSTED_EVENT)

    async def _notice(self, type_: str, account: AICreditAccount, payload: dict[str, Any]) -> None:
        await self._events.append(
            _system(self._ctx),
            type=type_,
            subject_type=SUBJECT,
            subject_id=account.id,
            payload=payload,
        )
        log.info("ai_credits_notice", type=type_)

    # ------------------------------------------------------------ credits in

    async def _open(self, at: datetime) -> AICreditAccount:
        account = await self._repo.account(lock=True)
        if account is not None:
            return account
        return await self._repo.add_account(
            AICreditAccount(
                tenant_id=self._ctx.tenant_id,
                balance=ZERO,
                cycle_started_at=at,
                cycle_credited=ZERO,
            )
        )

    async def credit(
        self,
        kind: CreditEntryKind,
        amount: Decimal,
        *,
        source_key: str,
        reason: str | None,
        actor_label: str,
        credit_request_id: uuid.UUID | None = None,
        new_cycle: bool = False,
        at: datetime | None = None,
    ) -> AICreditEntry:
        """Post a grant, top-up or adjustment; opens the account when missing. `new_cycle` starts
        a grant cycle at `at` (the monthly grant): the balance carried in plus this amount is
        what the cycle's low line is measured against."""
        if kind not in CREDIT_EVENTS:
            raise ValueError(f"credit() posts grants, top-ups and adjustments, not {kind}")
        value = _checked_amount(kind, amount)
        when = at or clock.now()
        account = await self._open(when)
        seen = await self._repo.entry_by_key(source_key)
        if seen is not None:
            log.info("ai_credits_duplicate", kind=kind.value)
            return seen
        before = account.balance
        after = before + value
        if after < ZERO:
            raise ConflictError(
                copy.AI_CREDITS["would_go_negative"].format(balance=_shown(before)),
                details={"code": "credits_would_go_negative", "balance": _q(before)},
            )
        if new_cycle:
            account.cycle_started_at = when
            account.cycle_credited = max(after, ZERO)
            account.low_notified_at = None
        elif value > ZERO:
            account.cycle_credited = account.cycle_credited + value
        account.balance = after
        if after > ZERO:
            account.exhausted_at = None
            if (
                account.low_notified_at is not None
                and after > account.cycle_credited * await self._low_ratio()
            ):
                account.low_notified_at = None
        entry = await self._repo.add_entry(
            AICreditEntry(
                tenant_id=self._ctx.tenant_id,
                kind=kind.value,
                # Keep ledger ordering on the same clock as usage, even for
                # backdated grants whose cycle starts before posting.
                created_at=clock.now(),
                amount=value,
                balance_after=after,
                source_key=source_key,
                reason=reason,
                credit_request_id=credit_request_id,
                actor_type=self._ctx.actor_type.value,
                actor_id=self._ctx.actor_id,
                actor_label=actor_label,
            )
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE if kind is CreditEntryKind.ADJUSTMENT else AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=account.id,
            summary=copy.AI_CREDITS[f"audit_{kind.value}"].format(
                amount=_shown(value if kind is CreditEntryKind.ADJUSTMENT else abs(value))
            ),
            changes={
                "kind": kind.value,
                "amount": _q(value),
                "balance_after": _q(after),
                "reason": reason,
            },
        )
        payload: dict[str, Any] = {
            "entry_id": str(entry.id),
            "amount": _q(value),
            "balance": _q(after),
            "reason": reason,
        }
        if kind is CreditEntryKind.TOP_UP:
            payload["credit_request_id"] = str(credit_request_id) if credit_request_id else None
            # The notice shows the balance against the cycle's credits.
            payload["cycle_credited"] = _q(account.cycle_credited)
        await self._events.append(
            self._ctx,
            type=CREDIT_EVENTS[kind],
            subject_type=SUBJECT,
            subject_id=account.id,
            payload=payload,
        )
        await self._repo.flush()
        return entry

    # ------------------------------------------------------------ expiry

    async def expire(self, *, source_key: str, at: datetime | None = None) -> AICreditEntry | None:
        """Lapse the unused balance (end of a grant cycle). No exhausted notice and no
        `exhausted_at`: a new grant follows. None when there is nothing to lapse."""
        account = await self._repo.account(lock=True)
        if account is None:
            return None
        seen = await self._repo.entry_by_key(source_key)
        if seen is not None:
            return seen
        lapsed = account.balance
        if lapsed <= ZERO:
            return None
        account.balance = ZERO
        entry = await self._repo.add_entry(
            AICreditEntry(
                tenant_id=self._ctx.tenant_id,
                created_at=at or clock.now(),
                kind=CreditEntryKind.EXPIRY.value,
                amount=-lapsed,
                balance_after=ZERO,
                source_key=source_key,
                actor_type=self._ctx.actor_type.value,
                actor_id=self._ctx.actor_id,
                actor_label=SYSTEM_LABEL,
            )
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=account.id,
            summary=copy.AI_CREDITS["audit_expiry"].format(amount=_shown(lapsed)),
            changes={
                "kind": CreditEntryKind.EXPIRY.value,
                "amount": _q(-lapsed),
                "balance_after": "0",
                "reason": None,
            },
        )
        await self._events.append(
            self._ctx,
            type=EXPIRED_EVENT,
            subject_type=SUBJECT,
            subject_id=account.id,
            payload={
                "entry_id": str(entry.id),
                "amount": _q(-lapsed),
                "cycle_started_at": account.cycle_started_at.isoformat(),
            },
        )
        await self._repo.flush()
        return entry
