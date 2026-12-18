"""Automations screen: stats per automation and its autonomy policies (BUILD_PROMPT §1.4, §10).

Levels change only when a person sets them here (or "allow similar" on an approval). Earned
autonomy only ever produces suggestions. Raising a level above `always_ask` needs the pair's
autonomy gate to be met on this workspace's evidence (ADR 0213): otherwise 409
`autonomy_gate_not_met`. Lowering is always allowed.
"""

from __future__ import annotations

import builtins
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core import clock, copy
from app.core.approval_constants import (
    AUTOMATION_ACTIONS,
    LEVEL_LADDER,
    ActionType,
    AutomationKey,
    AutonomyLevel,
    RecipientClass,
)
from app.core.autonomy import DEFAULT_RAISE_AFTER, EarnedStats, policy_violation, suggest_level
from app.core.autonomy_gates import (
    STRUCTURAL_CHECKS,
    ApprovalTally,
    GateEvidence,
    cap_check,
    evaluate_gate,
    gate_for,
    golden_not_run,
)
from app.core.constants import AuditAction
from app.core.exceptions import BadRequestError
from app.core.http import ensure_version
from app.core.shadow_metrics import empty_agreement
from app.core.tenancy import TenantContext
from app.models.approval import AutonomyPolicy
from app.repositories.approval import ApprovalRepositories, AutomationCounts
from app.schemas.automation import (
    AutomationRead,
    AutomationStats,
    AutonomySuggestionRead,
    LevelSuggestionRead,
    PolicyRead,
    PolicyStats,
    PolicyWrite,
    ratio,
)
from app.services.automation_readiness_service import (
    AutonomyGateNotMetError,
    DbGateEvidence,
    GateEvidenceSource,
    require_gate,
)

SUBJECT = "autonomy_policy"
STATS_WINDOW = timedelta(days=30)


def local_midnight(now: datetime, tz_name: str) -> datetime:
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    local = now.astimezone(zone)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


class AutomationService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        *,
        raise_after: int = DEFAULT_RAISE_AFTER,
        evidence: GateEvidenceSource | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._raise_after = raise_after
        self._evidence: GateEvidenceSource = evidence or DbGateEvidence.on(repos)

    async def list(self) -> builtins.list[AutomationRead]:
        now = clock.now()
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        today = local_midnight(now, tenant.timezone if tenant else "UTC")
        counts = await self._r.approvals.automation_counts(
            today_from=today, window_from=now - STATS_WINDOW
        )
        by_automation: dict[str, list[AutonomyPolicy]] = {}
        for policy in await self._r.policies.all():
            by_automation.setdefault(policy.automation, []).append(policy)
        return [
            self._automation(key, counts.get(key.value), by_automation.get(key.value, []))
            for key in AutomationKey
        ]

    async def put_policy(
        self, key: AutomationKey, body: PolicyWrite, *, expected_version: int | None = None
    ) -> PolicyRead:
        if body.action_type not in AUTOMATION_ACTIONS[key]:
            raise BadRequestError(
                copy.APPROVAL_ERRORS["action_not_in_automation"].format(
                    automation=copy.AUTOMATION_NAMES[key.value]
                )
            )
        violation = policy_violation(body.action_type, body.recipient_class, body.level)
        if violation is not None:
            raise BadRequestError(
                copy.APPROVAL_ERRORS["policy_not_allowed"].format(
                    reason=copy.ROUTE_REASON_LABELS[violation.value]
                ),
                details={"reason": violation.value},
            )
        policy = await self._r.policies.get_or_create_locked(
            tenant_id=self._ctx.tenant_id,
            automation=key.value,
            action_type=body.action_type.value,
            recipient_class=body.recipient_class.value,
            actor_id=self._ctx.actor_id,
        )
        if expected_version is not None:
            ensure_version(expected_version, policy.version)
        max_auto = await self._check_gate(key, body, policy)
        conditions = body.conditions.to_json()
        before = {
            "level": policy.level,
            "confidence_threshold": _str(policy.confidence_threshold),
            "conditions": dict(policy.conditions),
            "max_auto_per_day": policy.max_auto_per_day,
        }
        after = {
            "level": body.level.value,
            "confidence_threshold": _str(body.confidence_threshold),
            "conditions": conditions,
            "max_auto_per_day": max_auto,
        }
        policy.level = body.level.value
        policy.confidence_threshold = body.confidence_threshold
        policy.conditions = conditions
        policy.max_auto_per_day = max_auto
        changes = {k: {"from": before[k], "to": after[k]} for k in after if before[k] != after[k]}
        if changes:
            policy.version += 1
            policy.updated_by = self._ctx.actor_id
        await self._r.policies.flush()
        await self._r.policies.refresh(policy)
        if changes:
            await self._r.audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=policy.id,
                summary=f"{copy.AUTOMATION_NAMES[key.value]}: {copy.LEVEL_LABELS[policy.level]}",
                changes=changes,
            )
            await self._r.events.append(
                self._ctx,
                type="autonomy_policy.updated",
                subject_type=SUBJECT,
                subject_id=policy.id,
                payload={
                    "automation": key.value,
                    "action_type": policy.action_type,
                    "recipient_class": policy.recipient_class,
                    "level": policy.level,
                    "line": copy.ACTIVITY["policy_updated"].format(
                        automation=copy.AUTOMATION_NAMES[key.value],
                        level=copy.LEVEL_LABELS[policy.level],
                        action=copy.ACTION_LABELS[policy.action_type].lower(),
                    ),
                },
            )
        return self.policy_read(policy)

    async def _check_gate(
        self, key: AutomationKey, body: PolicyWrite, policy: AutonomyPolicy
    ) -> int | None:
        """The policy's daily cap after this write; 409 `autonomy_gate_not_met` when a raise
        lacks the gate's evidence, a level kept above always_ask breaks the gate's rules, or any
        write sets a cap above the gate's (lowering included)."""
        action, cls = body.action_type, body.recipient_class
        target, current = body.level, AutonomyLevel(policy.level)
        cap = (
            body.max_auto_per_day if body.max_auto_per_day is not None else policy.max_auto_per_day
        )
        gate = gate_for(action, cls)
        if cap is None and gate is not None and target is not AutonomyLevel.ALWAYS_ASK:
            cap = gate.cap_per_day
        if target is not AutonomyLevel.ALWAYS_ASK and (
            LEVEL_LADDER.index(target) > LEVEL_LADDER.index(current)
        ):
            await require_gate(
                self._evidence,
                key,
                action,
                cls,
                target,
                current_level=current,
                max_auto_per_day=cap,
            )
            return cap
        if target is not AutonomyLevel.ALWAYS_ASK and target is current:
            # The same level again: the evidence was checked when it was raised; the policy
            # itself must still fit its gate (one exists, allows the level, cap within it).
            result = evaluate_gate(
                action,
                cls,
                target,
                GateEvidence(
                    shadow=empty_agreement(action.value, cls.value),
                    approvals=ApprovalTally(),
                    golden=golden_not_run(None, "not_needed"),
                ),
                current_level=current,
                max_auto_per_day=cap,
            )
            result = replace(
                result, checks=tuple(c for c in result.checks if c.key in STRUCTURAL_CHECKS)
            )
        elif cap is not None:
            # Lowering (or always_ask) is always allowed, but never with a cap above the gate's.
            result = cap_check(action, cls, target, cap)
        else:
            return cap
        if not result.met:
            raise AutonomyGateNotMetError(result, action, cls)
        return cap

    async def suggestions(self) -> builtins.list[AutonomySuggestionRead]:
        """Every policy with an earned-autonomy suggestion, raises first. Never applied here."""
        out: builtins.list[AutonomySuggestionRead] = []
        for policy in await self._r.policies.all():
            read = self.policy_read(policy)
            if read.suggestion is None:
                continue
            out.append(
                AutonomySuggestionRead(
                    policy_id=read.id,
                    automation=read.automation,
                    automation_name=copy.AUTOMATION_NAMES[read.automation.value],
                    action_type=read.action_type,
                    action_label=read.action_label,
                    recipient_class=read.recipient_class,
                    level=read.level,
                    direction=read.suggestion.direction,
                    to_level=read.suggestion.to_level,
                    message=read.suggestion.message,
                    consecutive_approved_as_is=read.stats.consecutive_approved_as_is,
                    rejected_total=read.stats.rejected_total,
                )
            )
        out.sort(key=lambda s: (s.direction != "raise", s.automation.value, s.action_type.value))
        return out

    # ---------------------------------------------------------------- reads

    def _automation(
        self,
        key: AutomationKey,
        counts: AutomationCounts | None,
        policies: builtins.list[AutonomyPolicy],
    ) -> AutomationRead:
        level = max(
            (AutonomyLevel(p.level) for p in policies),
            key=LEVEL_LADDER.index,
            default=AutonomyLevel.ALWAYS_ASK,
        )
        c = counts or AutomationCounts(key.value, 0, 0, 0, 0, 0, 0, 0)
        return AutomationRead(
            key=key,
            name=copy.AUTOMATION_NAMES[key.value],
            level=level,
            level_label=copy.LEVEL_LABELS[level.value],
            action_types=sorted(AUTOMATION_ACTIONS[key]),
            stats=AutomationStats(
                today=c.today,
                pending=c.pending,
                decided=c.decided,
                accuracy=ratio(c.approved_as_is + c.edited, c.decided),
                approved_as_is=ratio(c.approved_as_is, c.decided),
                automatic=c.automatic,
            ),
            policies=[self.policy_read(p) for p in policies],
        )

    def policy_read(self, policy: AutonomyPolicy) -> PolicyRead:
        level = AutonomyLevel(policy.level)
        stats = EarnedStats(
            consecutive_approved_as_is=policy.consecutive_approved_as_is,
            approved_as_is_total=policy.approved_as_is_total,
            edited_total=policy.edited_total,
            rejected_total=policy.rejected_total,
            last_rejection_at=policy.last_rejection_at,
            last_decision_at=policy.last_decision_at,
        )
        suggestion = suggest_level(
            level,
            stats,
            ActionType(policy.action_type),
            RecipientClass(policy.recipient_class),
            raise_after=self._raise_after,
        )
        return PolicyRead(
            id=policy.id,
            automation=AutomationKey(policy.automation),
            action_type=ActionType(policy.action_type),
            action_label=copy.ACTION_LABELS[policy.action_type],
            recipient_class=RecipientClass(policy.recipient_class),
            recipient_class_label=copy.RECIPIENT_CLASS_LABELS[policy.recipient_class],
            level=level,
            level_label=copy.LEVEL_LABELS[level.value],
            conditions=dict(policy.conditions),
            confidence_threshold=policy.confidence_threshold,
            stats=PolicyStats(
                consecutive_approved_as_is=stats.consecutive_approved_as_is,
                approved_as_is_total=stats.approved_as_is_total,
                edited_total=stats.edited_total,
                rejected_total=stats.rejected_total,
                last_rejection_at=stats.last_rejection_at,
                last_decision_at=stats.last_decision_at,
            ),
            suggestion=(
                LevelSuggestionRead(
                    direction=suggestion.direction,
                    to_level=suggestion.to_level,
                    message=copy.LEVEL_SUGGESTIONS[suggestion.direction].format(
                        count=stats.consecutive_approved_as_is,
                        level=copy.LEVEL_LABELS[suggestion.to_level.value],
                    ),
                )
                if suggestion
                else None
            ),
            max_auto_per_day=policy.max_auto_per_day,
            demoted_at=policy.demoted_at,
            demoted_reason=policy.demoted_reason,
            version=policy.version,
            updated_at=policy.updated_at,
        )


def _str(value: object) -> str | None:
    return None if value is None else format(value, "f") if not isinstance(value, str) else value
