"""`AIFeatureService` and `AIFeatureGate` with in-memory repositories (ADR 0080)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.ai_features import PLATFORM_ONLY_FEATURES, AIFeature, AIMode, FeatureReason
from app.core.exceptions import (
    AIFeatureDisabledError,
    BadRequestError,
    ConflictError,
    NotFoundError,
)
from app.core.tenancy import TenantContext
from app.models.ai_feature import AIFeatureSetting
from app.services.ai_feature_service import AIFeatureGate, AIFeatureService, feature_enabled
from tests.ai_switches import deployment


class FakeRepo:
    def __init__(self) -> None:
        self.rows: dict[str, AIFeatureSetting] = {}
        self.queries = 0
        # Feature keys a used-up `pause` allowance stops (ADR 0214).
        self.paused: frozenset[str] = frozenset()

    async def switches(self) -> dict[str, bool]:
        self.queries += 1
        return {k: r.enabled for k, r in self.rows.items()}

    async def state(self) -> tuple[dict[str, bool], dict[str, AIMode]]:
        self.queries += 1
        return (
            {k: r.enabled for k, r in self.rows.items()},
            {k: AIMode(r.mode) for k, r in self.rows.items() if r.mode is not None},
        )

    async def paused_features(self, at: datetime) -> frozenset[str]:
        self.queries += 1
        return self.paused

    async def for_key(self, key: str, *, lock: bool = False) -> AIFeatureSetting | None:
        return self.rows.get(key)

    async def credit_account(self) -> None:
        """Not on AI credits (#709): nothing pauses on credits."""
        return None

    async def platform_off(self) -> frozenset[str]:
        """No EximFlow override (#716)."""
        return frozenset()

    async def list(self, *, limit: int = 50, offset: int = 0) -> list[AIFeatureSetting]:
        return list(self.rows.values())

    async def add(self, obj: AIFeatureSetting) -> AIFeatureSetting:
        obj.id = uuid.uuid4()
        obj.updated_at = datetime(2026, 12, 1, tzinfo=UTC)
        self.rows[obj.feature] = obj
        return obj

    async def flush(self) -> None:
        return None

    async def refresh(self, obj: AIFeatureSetting) -> None:
        return None


class Recorder:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    async def record(self, ctx: TenantContext, **kw: Any) -> None:
        self.items.append(kw)

    async def append(self, ctx: TenantContext, **kw: Any) -> None:
        self.items.append(kw)


def service(
    tenant_a: TenantContext, repo: FakeRepo, **kw: Any
) -> tuple[AIFeatureService, Recorder, Recorder]:
    audit, events = Recorder(), Recorder()
    svc = AIFeatureService(tenant_a, repo, audit, events, **kw)  # type: ignore[arg-type]
    return svc, audit, events


async def test_overview_defaults_every_feature_on(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    view = await svc.overview()
    assert view.enabled
    assert view.reason is FeatureReason.ON
    # Platform-only features (#169) are never listed for a workspace.
    assert [f.key for f in view.features] == [
        f for f in AIFeature if f not in PLATFORM_ONLY_FEATURES
    ]
    assert all(f.enabled and f.can_enable and f.manual for f in view.features)


async def test_turning_a_feature_off_is_audited_once_and_takes_effect(
    tenant_a: TenantContext,
) -> None:
    repo = FakeRepo()
    svc, audit, events = service(tenant_a, repo, deployment=deployment())
    view = await svc.set("purser", False)
    purser = next(f for f in view.features if f.key is AIFeature.PURSER)
    assert not purser.enabled
    assert purser.reason is FeatureReason.FEATURE_OFF_FOR_WORKSPACE
    assert purser.can_enable
    assert not await svc.enabled(AIFeature.PURSER)
    assert await svc.enabled(AIFeature.SMART_INBOX)
    assert len(audit.items) == 1
    assert audit.items[0]["changes"] == {
        "mode": {"from": "on", "to": "off"},
        "enabled": {"from": True, "to": False},
    }
    assert events.items[0]["type"] == "ai_feature.changed"
    # Setting the same value again changes nothing and records nothing.
    await svc.set("purser", False)
    assert len(audit.items) == 1
    with pytest.raises(AIFeatureDisabledError):
        await svc.require(AIFeature.PURSER)
    await svc.set("purser", True)
    assert await svc.enabled(AIFeature.PURSER)
    assert len(audit.items) == 2


async def test_the_workspace_master_switch_turns_everything_off(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    view = await svc.set("all", False)
    assert not view.enabled
    assert view.reason is FeatureReason.AI_OFF_FOR_WORKSPACE
    assert all(f.reason is FeatureReason.AI_OFF_FOR_WORKSPACE for f in view.features)


async def test_cannot_turn_on_beyond_the_deployment(tenant_a: TenantContext) -> None:
    svc, _audit, _ = service(
        tenant_a, FakeRepo(), deployment=deployment(off={AIFeature.FREIGHT_QUOTES})
    )
    with pytest.raises(ConflictError) as caught:
        await svc.set("freight_quotes", True)
    assert caught.value.details is not None
    assert caught.value.details["code"] == "ai_feature_unavailable"
    # Turning off is always allowed.
    await svc.set("freight_quotes", False)
    view = await svc.overview()
    fq = next(f for f in view.features if f.key is AIFeature.FREIGHT_QUOTES)
    assert fq.reason is FeatureReason.FEATURE_OFF_FOR_DEPLOYMENT
    assert not fq.can_enable
    with pytest.raises(ConflictError):
        await service(tenant_a, FakeRepo(), deployment=deployment(ai=False))[0].set("all", True)


async def test_unknown_key_is_not_found(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    with pytest.raises(NotFoundError):
        await svc.set("telepathy", False)


async def test_deployment_off_needs_no_query(tenant_a: TenantContext) -> None:
    repo = FakeRepo()
    svc, _, _ = service(tenant_a, repo, deployment=deployment(ai=False))
    assert not await svc.enabled(AIFeature.SMART_INBOX)
    assert repo.queries == 0
    assert not await feature_enabled(repo, AIFeature.SMART_INBOX, deployment(ai=False))  # type: ignore[arg-type]
    assert repo.queries == 0


async def test_gate_reads_the_workspace_in_its_own_scope(tenant_a: TenantContext) -> None:
    repo = FakeRepo()
    repo.rows["memory"] = AIFeatureSetting(feature="memory", enabled=False)
    opened: list[TenantContext] = []

    @asynccontextmanager
    async def scope(ctx: TenantContext) -> AsyncIterator[FakeRepo]:
        opened.append(ctx)
        yield repo

    gate = AIFeatureGate(scope, deployment=deployment())  # type: ignore[arg-type]
    assert not await gate.enabled(tenant_a, AIFeature.MEMORY)
    assert await gate.enabled(tenant_a, AIFeature.SKILLS)
    assert opened == [tenant_a, tenant_a]
    with pytest.raises(AIFeatureDisabledError):
        await gate.require(tenant_a, AIFeature.MEMORY)
    off = AIFeatureGate(scope, deployment=deployment(off={AIFeature.SKILLS}))  # type: ignore[arg-type]
    assert not await off.enabled(tenant_a, AIFeature.SKILLS)
    assert len(opened) == 3  # no scope opened for a deployment-level "off"


# ---------------------------------------------------------------- modes (ADR 0212)


async def test_setting_shadow_is_audited_and_runs_unseen(tenant_a: TenantContext) -> None:
    repo = FakeRepo()
    svc, audit, events = service(tenant_a, repo, deployment=deployment())
    view = await svc.set("document_reading", mode=AIMode.SHADOW)
    reading = next(f for f in view.features if f.key is AIFeature.DOCUMENT_READING)
    assert reading.mode is AIMode.SHADOW
    assert not reading.enabled
    assert reading.workspace_mode is AIMode.SHADOW
    assert reading.reason is FeatureReason.SHADOW_FOR_WORKSPACE
    assert reading.shadow_supported
    assert await svc.mode(AIFeature.DOCUMENT_READING) is AIMode.SHADOW
    assert not await svc.enabled(AIFeature.DOCUMENT_READING)
    assert repo.rows["document_reading"].enabled is True
    assert repo.rows["document_reading"].mode == "shadow"
    assert audit.items[-1]["changes"] == {"mode": {"from": "on", "to": "shadow"}}
    assert events.items[-1]["payload"]["mode"] == "shadow"
    with pytest.raises(AIFeatureDisabledError) as caught:
        await svc.require(AIFeature.DOCUMENT_READING)
    assert caught.value.reason == "shadow_for_workspace"
    # Back on with the older on/off form.
    await svc.set("document_reading", True)
    assert await svc.mode(AIFeature.DOCUMENT_READING) is AIMode.ON


async def test_shadow_is_refused_for_a_feature_that_cannot_run_unseen(
    tenant_a: TenantContext,
) -> None:
    svc, audit, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    with pytest.raises(ConflictError) as caught:
        await svc.set("purser", mode=AIMode.SHADOW)
    assert caught.value.details is not None
    assert caught.value.details["code"] == "ai_shadow_unsupported"
    assert audit.items == []


async def test_all_in_shadow_turns_unsupported_features_off(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    view = await svc.set("all", mode=AIMode.SHADOW)
    assert view.mode is AIMode.SHADOW
    assert view.reason is FeatureReason.SHADOW_FOR_WORKSPACE
    modes = {f.key: f.mode for f in view.features}
    assert modes[AIFeature.SMART_INBOX] is AIMode.SHADOW
    assert modes[AIFeature.PURSER] is AIMode.OFF


async def test_the_deployment_default_caps_every_workspace(tenant_a: TenantContext) -> None:
    switches = deployment()
    capped = type(switches)(switches.ai_enabled, switches.features, AIMode.SHADOW)
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=capped)
    view = await svc.set("follow_ups", mode=AIMode.ON)
    follow_ups = next(f for f in view.features if f.key is AIFeature.FOLLOW_UPS)
    assert follow_ups.mode is AIMode.SHADOW
    assert follow_ups.deployment_mode is AIMode.SHADOW
    assert follow_ups.workspace_mode is AIMode.ON
    assert view.deployment_mode is AIMode.SHADOW


@pytest.mark.parametrize(
    ("enabled", "mode", "code"),
    [
        (None, None, "ai_mode_missing"),
        (False, AIMode.ON, "ai_mode_conflict"),
        (True, AIMode.OFF, "ai_mode_conflict"),
    ],
)
async def test_enabled_and_mode_must_agree(
    tenant_a: TenantContext, enabled: bool | None, mode: AIMode | None, code: str
) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment())
    with pytest.raises(BadRequestError) as caught:
        await svc.set("smart_inbox", enabled, mode=mode)
    assert caught.value.details is not None
    assert caught.value.details["code"] == code


async def test_shadow_beyond_the_deployment_is_refused(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a, FakeRepo(), deployment=deployment(off={AIFeature.FREIGHT_QUOTES}))
    with pytest.raises(ConflictError) as caught:
        await svc.set("freight_quotes", mode=AIMode.SHADOW)
    assert caught.value.details is not None
    assert caught.value.details["code"] == "ai_feature_unavailable"
