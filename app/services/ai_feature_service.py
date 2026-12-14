"""AI feature switches (ADR 0080): effective state per workspace, the switches screen, and the
gate every AI path checks before it calls a model or proposes anything.

- `AIFeatureService` works in the request's tenant transaction (endpoints, `require_ai`).
- `AIFeatureGate` opens its own short transaction (workers, the model router's backstop).
- `feature_enabled` reads the switches inside a caller's unit of work (timer handlers).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Final

from app.core import clock, copy
from app.core.ai_credit_policy import over_cap, runaway_cap
from app.core.ai_credits import ZERO
from app.core.ai_features import (
    MASTER_KEY,
    PLATFORM_ONLY_FEATURES,
    SETTING_KEYS,
    SHADOW_FEATURES,
    AIFeature,
    AIMode,
    CreditPause,
    DeploymentSwitches,
    FeatureDecision,
    FeatureReason,
    PlatformOff,
    decide,
    disabled_error,
    master_decision,
    master_mode,
)
from app.core.config import get_settings
from app.core.constants import AuditAction
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.platform_ops_constants import PLATFORM_TENANT_ID
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.models.ai_feature import AIFeatureSetting
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.ai_feature import AIFeatureSettingRepository, ai_feature_settings
from app.schemas.ai_feature import AIFeatureRead, AIFeaturesRead
from app.services.ai_credit_policy_service import load_effective_policy

log = get_logger("ai_features")

SUBJECT = "ai_feature"

type SettingsScope = Callable[
    [TenantContext], AbstractAsyncContextManager[AIFeatureSettingRepository]
]


def deployment_switches() -> DeploymentSwitches:
    return get_settings().ai_switches


NO_CREDIT_PAUSE: Final = CreditPause()


async def credit_pause(repo: AIFeatureSettingRepository) -> CreditPause:
    """Do AI credits stop this workspace's metered features right now (#709, ADR 0760)? Read
    live, so a top-up, a policy change or a new cycle lifts it on the next decision.

    - No credit account: never (not on credits).
    - `exhausted`: the balance is 0 and the effective policy's at-zero mode is `pause`. In the
      default `continue_and_alert` mode AI carries on at 0 (usage is recorded as unfunded).
    - `cap_reached`: always on, whatever the mode: this cycle's usage (charged + unfunded) has
      reached `runaway_multiple x max(monthly_grant, cycle_credited)`. Off when both are 0.
    """
    account = await repo.credit_account()
    if account is None:
        return NO_CREDIT_PAUSE
    policy = await load_effective_policy(repo.db)
    if policy.pauses_at_zero and account.balance <= ZERO:
        # The earlier reason wins in `decide`, so the cap needs no sum.
        return CreditPause(exhausted=True)
    if runaway_cap(policy, account.cycle_credited) is None:
        return NO_CREDIT_PAUSE
    used = await repo.cycle_credit_usage(account.cycle_started_at)
    if over_cap(used, policy, account.cycle_credited):
        return CreditPause(cap_reached=True)
    return NO_CREDIT_PAUSE


async def feature_decision(
    repo: AIFeatureSettingRepository,
    feature: AIFeature,
    deployment: DeploymentSwitches | None = None,
) -> FeatureDecision:
    """For code already inside a tenant transaction (timer handlers, ingest). The deployment
    check comes first, so a feature off everywhere costs no query."""
    switches = deployment or deployment_switches()
    if not switches.allows(feature):
        return decide(feature, switches, {})
    workspace, modes = await repo.state()
    paused = await repo.paused_features(clock.now())
    credits = await credit_pause(repo)
    platform_off = await repo.platform_off()
    return decide(
        feature,
        switches,
        workspace,
        modes=modes,
        paused=paused,
        credits_exhausted=credits.exhausted,
        credits_cap_reached=credits.cap_reached,
        platform_off=platform_off,
    )


async def feature_enabled(
    repo: AIFeatureSettingRepository,
    feature: AIFeature,
    deployment: DeploymentSwitches | None = None,
) -> bool:
    """Is the feature `on`? (In `shadow` it is not: only shadow-aware code runs it.)"""
    return (await feature_decision(repo, feature, deployment)).enabled


async def feature_mode(
    repo: AIFeatureSettingRepository,
    feature: AIFeature,
    deployment: DeploymentSwitches | None = None,
) -> AIMode:
    """`off`, `shadow` or `on` for code inside a tenant transaction (ADR 0212)."""
    return (await feature_decision(repo, feature, deployment)).mode


def _stored_mode(row: AIFeatureSetting | None) -> AIMode:
    return row.effective_mode if row is not None else AIMode.ON


def requested_mode(enabled: bool | None, mode: AIMode | None) -> AIMode:
    """`PUT /ai/features/{key}` takes `enabled` (ADR 0080) or `mode` (ADR 0212)."""
    if mode is None and enabled is None:
        raise BadRequestError(
            copy.AI_FEATURE_ERRORS["mode_missing"], details={"code": "ai_mode_missing"}
        )
    if mode is None:
        return AIMode.ON if enabled else AIMode.OFF
    if enabled is not None and enabled != (mode is not AIMode.OFF):
        raise BadRequestError(
            copy.AI_FEATURE_ERRORS["mode_conflict"], details={"code": "ai_mode_conflict"}
        )
    return mode


class AIFeatureService:
    def __init__(
        self,
        ctx: TenantContext,
        repo: AIFeatureSettingRepository,
        audit: AuditRepository,
        events: EventRepository,
        *,
        deployment: DeploymentSwitches | None = None,
    ) -> None:
        self._ctx = ctx
        self._repo = repo
        self._audit = audit
        self._events = events
        self._deployment = deployment or deployment_switches()
        self._cache: tuple[dict[str, bool], dict[str, AIMode]] | None = None
        self._paused: frozenset[str] | None = None
        self._credits: CreditPause | None = None
        self._platform: PlatformOff | None = None

    async def _state(self) -> tuple[Mapping[str, bool], Mapping[str, AIMode]]:
        if self._cache is None:
            self._cache = await self._repo.state()
        return self._cache

    async def _paused_features(self) -> frozenset[str]:
        """Features a used-up `pause` allowance stops this month (ADR 0214)."""
        if self._paused is None:
            self._paused = await self._repo.paused_features(clock.now())
        return self._paused

    async def _credit_pause(self) -> CreditPause:
        """Whether AI credits stop metered features (#709), read once per service instance."""
        if self._credits is None:
            self._credits = await credit_pause(self._repo)
        return self._credits

    async def _platform_off(self) -> PlatformOff:
        """What EximFlow turned off for the workspace (#716), read once per service instance."""
        if self._platform is None:
            self._platform = await self._repo.platform_off()
        return self._platform

    async def decision(self, feature: AIFeature) -> FeatureDecision:
        if not self._deployment.allows(feature):
            return decide(feature, self._deployment, {})
        workspace, modes = await self._state()
        credits = await self._credit_pause()
        return decide(
            feature,
            self._deployment,
            workspace,
            modes=modes,
            paused=await self._paused_features(),
            credits_exhausted=credits.exhausted,
            credits_cap_reached=credits.cap_reached,
            platform_off=await self._platform_off(),
        )

    async def enabled(self, feature: AIFeature) -> bool:
        return (await self.decision(feature)).enabled

    async def mode(self, feature: AIFeature) -> AIMode:
        return (await self.decision(feature)).mode

    async def require(self, feature: AIFeature) -> None:
        """Raise `AIFeatureDisabledError` (409, `ai_feature_disabled`) when the feature is off."""
        decision = await self.decision(feature)
        if not decision.enabled:
            raise disabled_error(decision)

    def _is_platform(self) -> bool:
        """The platform system workspace (#169): the only one that sees platform-only features."""
        return self._ctx.tenant_id == PLATFORM_TENANT_ID

    async def overview(self) -> AIFeaturesRead:
        rows = {r.feature: r for r in await self._repo.list(limit=len(SETTING_KEYS))}
        switches = {k: r.enabled for k, r in rows.items()}
        modes = {k: AIMode(r.mode) for k, r in rows.items() if r.mode is not None}
        platform_off = await self._platform_off() if self._deployment.ai_enabled else frozenset()
        master = master_decision(self._deployment, switches, modes, platform_off=platform_off)
        workspace_master = _stored_mode(rows.get(MASTER_KEY))
        paused = await self._paused_features() if self._deployment.ai_enabled else frozenset()
        credits = await self._credit_pause() if self._deployment.ai_enabled else NO_CREDIT_PAUSE
        features = []
        for feature in AIFeature:
            if feature in PLATFORM_ONLY_FEATURES and not self._is_platform():  # --- #169
                continue
            d = decide(
                feature,
                self._deployment,
                switches,
                modes=modes,
                paused=paused,
                credits_exhausted=credits.exhausted,
                credits_cap_reached=credits.cap_reached,
                platform_off=platform_off,
            )
            row = rows.get(feature.value)
            features.append(
                AIFeatureRead(
                    key=feature,
                    name=copy.AI_FEATURE_NAMES[feature.value],
                    description=copy.AI_FEATURE_DESCRIPTIONS[feature.value],
                    enabled=d.enabled,
                    mode=d.mode,
                    mode_label=copy.AI_MODE_LABELS[d.mode.value],
                    reason=d.reason,
                    reason_label=copy.AI_FEATURE_REASONS[d.reason.value],
                    deployment_enabled=d.deployment_enabled,
                    deployment_mode=d.deployment_mode,
                    workspace_enabled=d.workspace_enabled,
                    workspace_mode=_stored_mode(row),
                    can_enable=d.deployment_enabled,
                    shadow_supported=feature in SHADOW_FEATURES,
                    manual=copy.AI_FEATURE_MANUAL[feature.value],
                    updated_at=row.updated_at if row else None,
                    updated_by=row.updated_by if row else None,
                )
            )
        mode = (
            AIMode.OFF
            if master is FeatureReason.PLATFORM_OVERRIDE
            else master_mode(self._deployment, switches, modes)
        )
        return AIFeaturesRead(
            enabled=master is FeatureReason.ON,
            mode=mode,
            mode_label=copy.AI_MODE_LABELS[mode.value],
            reason=master,
            reason_label=copy.AI_FEATURE_REASONS[master.value],
            deployment_enabled=self._deployment.ai_enabled,
            deployment_mode=self._deployment.default_mode
            if self._deployment.ai_enabled
            else AIMode.OFF,
            workspace_enabled=switches.get(MASTER_KEY, True),
            workspace_mode=workspace_master,
            features=features,
        )

    async def set(
        self, key: str, enabled: bool | None = None, *, mode: AIMode | None = None
    ) -> AIFeaturesRead:
        """Set the workspace's switch for `key` (a feature, or `all`) to `off`, `shadow` or `on`
        (`enabled` is the older on/off form). Turning off always works; anything else works only
        within what the deployment allows, and `shadow` only for features that can run in it."""
        if key not in SETTING_KEYS or (  # --- #169 platform-only features
            key in PLATFORM_ONLY_FEATURES and not self._is_platform()
        ):
            raise NotFoundError(
                copy.AI_FEATURE_ERRORS["unknown"].format(key=key[:40]),
                details={"code": "ai_feature_unknown"},
            )
        target = requested_mode(enabled, mode)
        enabled = target is not AIMode.OFF
        name = copy.AI_FEATURE_NAMES[key]
        if target is AIMode.SHADOW and key != MASTER_KEY and AIFeature(key) not in SHADOW_FEATURES:
            raise ConflictError(
                copy.AI_FEATURE_ERRORS["shadow_unsupported"].format(name=name),
                details={"code": "ai_shadow_unsupported", "feature": key},
            )
        if enabled:
            allowed = (
                self._deployment.ai_enabled
                if key == MASTER_KEY
                else self._deployment.allows(AIFeature(key))
            )
            if not allowed:
                reason = (
                    FeatureReason.AI_OFF_FOR_DEPLOYMENT
                    if not self._deployment.ai_enabled
                    else FeatureReason.FEATURE_OFF_FOR_DEPLOYMENT
                )
                raise ConflictError(
                    copy.AI_FEATURE_ERRORS["unavailable"].format(
                        name=name, reason=copy.AI_FEATURE_REASONS[reason.value]
                    ),
                    details={"code": "ai_feature_unavailable", "feature": key, "reason": reason},
                )
        row = await self._repo.for_key(key, lock=True)
        before = row.enabled if row is not None else True
        before_mode = _stored_mode(row)
        if row is None:
            row = await self._repo.add(
                AIFeatureSetting(
                    tenant_id=self._ctx.tenant_id,
                    feature=key,
                    enabled=enabled,
                    mode=target.value,
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
        elif row.enabled != enabled or row.mode != target.value:
            row.enabled = enabled
            row.mode = target.value
            row.updated_by = self._ctx.actor_id
            await self._repo.flush()
        if before_mode is not target:
            verb = {
                AIMode.ON: "turned_on",
                AIMode.OFF: "turned_off",
                AIMode.SHADOW: "turned_shadow",
            }
            line = copy.AI_FEATURE_ERRORS[verb[target]].format(name=name)
            changes: dict[str, object] = {"mode": {"from": before_mode.value, "to": target.value}}
            if before != enabled:
                changes["enabled"] = {"from": before, "to": enabled}
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE.value,
                subject_type=SUBJECT,
                subject_id=row.id,
                summary=line,
                changes=changes,
            )
            await self._events.append(
                self._ctx,
                type="ai_feature.changed",
                subject_type=SUBJECT,
                subject_id=row.id,
                payload={"feature": key, "enabled": enabled, "mode": target.value, "line": line},
            )
            log.info("ai_feature_changed", feature=key, enabled=enabled, mode=target.value)
        self._cache = None
        self._paused = None
        self._credits = None
        self._platform = None
        await self._repo.refresh(row)
        return await self.overview()


class AIFeatureGate:
    """The switches for code outside a request: workers and the model router. Each check opens
    one short tenant transaction (no check at all when the deployment has the feature off)."""

    def __init__(
        self, scope: SettingsScope, *, deployment: DeploymentSwitches | None = None
    ) -> None:
        self._scope = scope
        self._deployment = deployment

    @classmethod
    def on(cls, sessions: SessionMaker) -> AIFeatureGate:
        def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIFeatureSettingRepository]:
            return ai_feature_settings(ctx, sessions)

        return cls(scope)

    def _switches(self) -> DeploymentSwitches:
        return self._deployment or deployment_switches()

    async def decision(self, ctx: TenantContext, feature: AIFeature) -> FeatureDecision:
        switches = self._switches()
        if not switches.allows(feature):
            return decide(feature, switches, {})
        async with self._scope(ctx) as repo:
            workspace, modes = await repo.state()
            paused = await repo.paused_features(clock.now())
            credits = await credit_pause(repo)
            platform_off = await repo.platform_off()
        return decide(
            feature,
            switches,
            workspace,
            modes=modes,
            paused=paused,
            credits_exhausted=credits.exhausted,
            credits_cap_reached=credits.cap_reached,
            platform_off=platform_off,
        )

    async def enabled(self, ctx: TenantContext, feature: AIFeature) -> bool:
        return (await self.decision(ctx, feature)).enabled

    async def mode(self, ctx: TenantContext, feature: AIFeature) -> AIMode:
        """`off`, `shadow` or `on` (ADR 0212)."""
        return (await self.decision(ctx, feature)).mode

    async def require(self, ctx: TenantContext, feature: AIFeature) -> None:
        decision = await self.decision(ctx, feature)
        if not decision.enabled:
            raise disabled_error(decision)
