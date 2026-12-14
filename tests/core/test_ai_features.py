"""AI feature switches (ADR 0080): the effective state is deployment AND workspace, per feature."""

from __future__ import annotations

import itertools

import pytest

from app.core import copy
from app.core.ai_features import (
    MASTER_KEY,
    SETTING_KEYS,
    AIFeature,
    DeploymentSwitches,
    FeatureReason,
    decide,
    disabled_error,
    master_decision,
)
from app.core.approval_constants import AutomationKey
from app.core.config import Settings

BOOLS = (True, False)


def switches(ai: bool, feature: AIFeature, feature_on: bool) -> DeploymentSwitches:
    return DeploymentSwitches(
        ai_enabled=ai, features={f: (feature_on if f is feature else True) for f in AIFeature}
    )


@pytest.mark.parametrize("feature", list(AIFeature))
@pytest.mark.parametrize(
    ("env_ai", "env_feature", "ws_ai", "ws_feature"), list(itertools.product(BOOLS, repeat=4))
)
def test_switch_matrix_env_and_workspace(
    feature: AIFeature, env_ai: bool, env_feature: bool, ws_ai: bool, ws_feature: bool
) -> None:
    workspace = {MASTER_KEY: ws_ai, feature.value: ws_feature}
    d = decide(feature, switches(env_ai, feature, env_feature), workspace)
    assert d.enabled is (env_ai and env_feature and ws_ai and ws_feature)
    assert d.deployment_enabled is (env_ai and env_feature)
    assert d.workspace_enabled is ws_feature
    if not env_ai:
        assert d.reason is FeatureReason.AI_OFF_FOR_DEPLOYMENT
    elif not env_feature:
        assert d.reason is FeatureReason.FEATURE_OFF_FOR_DEPLOYMENT
    elif not ws_ai:
        assert d.reason is FeatureReason.AI_OFF_FOR_WORKSPACE
    elif not ws_feature:
        assert d.reason is FeatureReason.FEATURE_OFF_FOR_WORKSPACE
    else:
        assert d.reason is FeatureReason.ON


@pytest.mark.parametrize("feature", list(AIFeature))
def test_a_workspace_without_settings_inherits_the_deployment(feature: AIFeature) -> None:
    assert decide(feature, switches(True, feature, True), {}).enabled
    assert not decide(feature, switches(True, feature, False), {}).enabled


def test_a_workspace_can_never_turn_on_what_the_deployment_has_off() -> None:
    feature = AIFeature.PURSER
    d = decide(feature, switches(True, feature, False), {MASTER_KEY: True, feature.value: True})
    assert not d.enabled
    assert d.reason is FeatureReason.FEATURE_OFF_FOR_DEPLOYMENT


def test_other_features_are_unaffected_by_one_switch() -> None:
    workspace = {AIFeature.PURSER.value: False}
    deployment = DeploymentSwitches(True, {f: True for f in AIFeature})
    states = {f: decide(f, deployment, workspace).enabled for f in AIFeature}
    assert states.pop(AIFeature.PURSER) is False
    assert all(states.values())


@pytest.mark.parametrize(
    ("env_ai", "ws_ai", "reason"),
    [
        (True, True, FeatureReason.ON),
        (False, True, FeatureReason.AI_OFF_FOR_DEPLOYMENT),
        (True, False, FeatureReason.AI_OFF_FOR_WORKSPACE),
        (False, False, FeatureReason.AI_OFF_FOR_DEPLOYMENT),
    ],
)
def test_master_decision(env_ai: bool, ws_ai: bool, reason: FeatureReason) -> None:
    deployment = DeploymentSwitches(env_ai, {})
    assert master_decision(deployment, {MASTER_KEY: ws_ai}) is reason


def test_disabled_error_is_a_409_with_a_stable_code_and_the_manual_way() -> None:
    d = decide(AIFeature.DOCUMENT_READING, DeploymentSwitches(False, {}), {})
    err = disabled_error(d)
    assert err.http_status == 409
    assert err.details == {
        "code": "ai_feature_disabled",
        "feature": "document_reading",
        "reason": "ai_off_for_deployment",
    }
    assert copy.AI_FEATURE_MANUAL["document_reading"] in err.message
    assert "agent" not in err.message.lower()


def test_every_setting_key_has_copy_and_automations_are_features() -> None:
    for key in SETTING_KEYS:
        for table in (
            copy.AI_FEATURE_NAMES,
            copy.AI_FEATURE_DESCRIPTIONS,
            copy.AI_FEATURE_MANUAL,
        ):
            assert table[key].strip()
            assert "agent" not in table[key].lower()
    assert {a.value for a in AutomationKey} <= {f.value for f in AIFeature}
    for reason in FeatureReason:
        assert copy.AI_FEATURE_REASONS[reason.value]


def test_settings_defaults_everything_on_but_drafting_assist() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    sw = s.ai_switches
    assert sw.ai_enabled is True
    # Connected AI systems stay off until the red-team gate passes (ADR 0268, #138).
    assert {f for f in AIFeature if not sw.features[f]} == {
        AIFeature.DOCUMENT_DRAFTING,
        AIFeature.EXTERNAL_AGENTS,
        AIFeature.ONBOARDING_IMPORT,
        AIFeature.REGULATORY_WATCH,  # --- #169: off until its eval gate passes
    }


def test_settings_read_the_switches_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_ENABLED", "false")
    monkeypatch.setenv("AI_SMART_INBOX_ENABLED", "false")
    monkeypatch.setenv("COMPOSE_AI_ASSIST", "true")  # the older name still works
    sw = Settings(_env_file=None).ai_switches  # type: ignore[call-arg]
    assert sw.ai_enabled is False
    assert sw.features[AIFeature.SMART_INBOX] is False
    assert sw.features[AIFeature.DOCUMENT_DRAFTING] is True
    assert not sw.allows(AIFeature.PURSER)  # the master switch wins
