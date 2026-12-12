"""AI feature switches (ADR 0080): which AI features run, and why one doesn't.

Pure. A feature runs only when every switch on its path is on:

    AI_ENABLED (deployment) AND AI_<FEATURE>_ENABLED (deployment)
    AND no EximFlow override for the workspace (#716, ADR 0706)
    AND the workspace's "AI" switch AND the workspace's switch for the feature

A workspace can turn a feature off, never on beyond what the deployment allows. A feature that is
off never calls a model and never proposes anything on its own; the manual path for the same work
keeps working (CLAUDE.md hard rule 12: every AI action has a manual twin).

Modes (ADR 0210 §6, ADR 0212): a feature that runs is either `on` or in `shadow`. In shadow its jobs
run on real events and call models, but write only `shadow_runs`: nothing reaches records, approvals
or the outbox, and staff see nothing. The effective mode is the strictest of the deployment default
(`AI_DEFAULT_MODE`) and the workspace's switches (`off` < `shadow` < `on`). `enabled` means `on`, so
every code path that is not shadow-aware treats shadow as off. A feature whose jobs cannot run in
shadow (`SHADOW_FEATURES`) is off while its mode resolves to shadow.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

from app.core import copy
from app.core.ai_credits import FREE_FEATURES
from app.core.ai_usage import Meter, features_paused_by
from app.core.exceptions import AIFeatureDisabledError


class AIFeature(StrEnum):
    """One switch per AI feature. Keys match `AutomationKey` where the feature is an automation."""

    # Classify, link and analyse inbound email/WhatsApp; RFQ analysis; reply drafts.
    SMART_INBOX = "smart_inbox"
    # Read uploaded documents into fields (type, fields, second opinion).
    DOCUMENT_READING = "document_reading"
    # The AI review step of the Document check (name/address equivalence, correction drafts).
    DOCUMENT_CHECK = "document_check"
    # "Draft with AI" in document drafting (template variant, LC 45A wording).
    DOCUMENT_DRAFTING = "document_drafting"
    # Automatic chasers for documents and promises (follow-up steps on timers).
    FOLLOW_UPS = "follow_ups"
    # Reading a forwarder's reply into a freight quote.
    FREIGHT_QUOTES = "freight_quotes"
    # Applying carrier tracking to shipments: milestones, ETA, alerts, buyer updates, recovery plans.
    LIVE_TRACKING = "live_tracking"
    # Automatic payment reminders, broker amendment requests, payment advice reading.
    COLLECTIONS = "collections"
    # Purser, the chat assistant.
    PURSER = "purser"
    # Learning from feedback and using what was learned in AI prompts.
    MEMORY = "memory"
    # Skills: procedures Purser follows, and their evaluation.
    SKILLS = "skills"
    # AI column mapping for spreadsheet imports.
    IMPORT_MAPPING = "import_mapping"
    # The four desks (ADR 0210 §4, ADR 0456): each keeps its records moving and proposes actions.
    DOCUMENTATION_DESK = "documentation_desk"
    LOGISTICS_DESK = "logistics_desk"
    COLLECTIONS_DESK = "collections_desk"
    SALES_DESK = "sales_desk"
    # "Draft with AI" on every editor (POST /ai/drafts, ADR 0456).
    FORM_DRAFTS = "form_drafts"
    # Questions answered as reports (POST /reports/ask, ADR 0456).
    REPORT_QUESTIONS = "report_questions"
    # Voice notes and calls into records: transcripts and proposed tasks, notes and replies
    # (ADR 0210 §7, ADR 0463).
    VOICE_NOTES = "voice_notes"
    # Multilingual drafts with an English back-translation (ADR 0463).
    TRANSLATION = "translation"
    # --- #138 AG4 wave base: the customer's own AI tools over MCP, partners' MCP servers, a
    # party's AI system over A2A and carrier booking APIs (ADR 0268). Off for the deployment until
    # the red-team gate passes (#158). No shadow runs: not in SHADOW_FEATURES.
    EXTERNAL_AGENTS = "external_agents"
    # --- #663 onboarding import (ADR 0724): reading a new customer's old documents into proposed
    # records. Off for the deployment until the accuracy gate passes (#691). Not in
    # SHADOW_FEATURES: proposals are never acted on without a person, so the gate is the switch.
    ONBOARDING_IMPORT = "onboarding_import"
    # --- #179 AI twins base (ADR 0080 amendment, ADR 0210 §6): HS/ECCN suggestions, screening hit
    # explanations and the other compliance twins. Every output is an `ai_suggestions` row a
    # person accepts or dismisses; nothing is ever "cleared" by AI. Joins SHADOW_FEATURES with its
    # first twin's `ShadowJob` (app/core/shadow.py), as the desks do.
    COMPLIANCE_ASSIST = "compliance_assist"
    # --- #169 regulatory watch (ADR 0269): proposes country-pack changes from regulators' pages,
    # for EximFlow staff; runs only in the platform workspace and is never billed. Off, fetching
    # and change detection still raise "source changed" items for a person.
    REGULATORY_WATCH = "regulatory_watch"


class AIMode(StrEnum):
    """How a feature runs (ADR 0212). Ordered: `off` < `shadow` < `on`."""

    OFF = "off"
    SHADOW = "shadow"
    ON = "on"


_MODE_RANK: Final[dict[AIMode, int]] = {AIMode.OFF: 0, AIMode.SHADOW: 1, AIMode.ON: 2}


def stricter(*modes: AIMode) -> AIMode:
    """The strictest of the modes given (`off` wins over `shadow`, `shadow` over `on`)."""
    if not modes:
        raise ValueError("stricter() needs at least one mode")
    return min(modes, key=_MODE_RANK.__getitem__)


# Features whose jobs can run in shadow (ADR 0212): every job they own writes to a `ShadowSink`
# instead of records, approvals or the outbox. For any other feature `shadow` means `off`.
SHADOW_FEATURES: Final = frozenset(
    {
        AIFeature.SMART_INBOX,
        AIFeature.DOCUMENT_READING,
        AIFeature.FOLLOW_UPS,
        AIFeature.FREIGHT_QUOTES,
        AIFeature.LIVE_TRACKING,
        AIFeature.COLLECTIONS,
        # --- #127 voice notes: transcription and reading write `voice_note_reading` shadow runs.
        AIFeature.VOICE_NOTES,
        # The four desks join when their shadow runs exist (desk `ShadowJob`s, ADR 0456);
        # translation joins with its ShadowJob (#131).
    }
)

# --- #169 features only the platform workspace runs (EximFlow staff tooling): a tenant's
# `/ai/features` never lists them and a tenant can't set them (404 `ai_feature_unknown`).
PLATFORM_ONLY_FEATURES: Final = frozenset({AIFeature.REGULATORY_WATCH})
# --- end #169

# The workspace-wide switch (`PUT /ai/features/all`).
MASTER_KEY: Final = "all"

# Every key a workspace setting may carry (mirrored by a CHECK constraint, migration 0043).
SETTING_KEYS: Final = (MASTER_KEY, *(f.value for f in AIFeature))


class FeatureReason(StrEnum):
    """Why a feature is in its effective state; the first switch that is off wins."""

    ON = "on"
    AI_OFF_FOR_DEPLOYMENT = "ai_off_for_deployment"
    FEATURE_OFF_FOR_DEPLOYMENT = "feature_off_for_deployment"
    AI_OFF_FOR_WORKSPACE = "ai_off_for_workspace"
    FEATURE_OFF_FOR_WORKSPACE = "feature_off_for_workspace"
    # Running in shadow (ADR 0212): measured in the background, nobody sees its output.
    SHADOW_FOR_DEPLOYMENT = "shadow_for_deployment"
    SHADOW_FOR_WORKSPACE = "shadow_for_workspace"
    # Shadow was asked for, but this feature's work can't run in the background: it is off.
    SHADOW_UNSUPPORTED = "shadow_unsupported"
    # The workspace's switches are on, but a meter this feature uses has reached a `pause`
    # allowance this month (ADR 0214). Clears by itself next month or when the allowance changes.
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    # The workspace's AI credits are used up and its credit policy says `pause` at 0 (#709,
    # ADR 0702, ADR 0760). Clears when credits are added.
    CREDITS_EXHAUSTED = "credits_exhausted"
    # This cycle's AI usage reached the runaway cap (the policy's multiple x the grant, #709,
    # ADR 0760 §5). Always on; clears with more credits, a higher multiple or the next cycle.
    CREDITS_CAP_REACHED = "credits_cap_reached"
    # EximFlow turned all AI, or this feature, off for the workspace from `/ops/v1`, above the
    # workspace's own switches (#716, ADR 0706). Stops shadow too. Clears when the override goes.
    PLATFORM_OVERRIDE = "platform_override"


# Reasons that pause a feature whose switches are on (usage limits, not switches).
PAUSE_REASONS: Final = frozenset(
    {
        FeatureReason.ALLOWANCE_EXHAUSTED,
        FeatureReason.CREDITS_EXHAUSTED,
        FeatureReason.CREDITS_CAP_REACHED,
    }
)


# Features AI credits can pause (#709): every feature a meter pauses, less the free ones (#706).
# A feature with no meter, or a free one (`onboarding_import`), never pauses on credits.
CREDIT_PAUSABLE: Final = features_paused_by(Meter) - FREE_FEATURES


# What `/ops/v1` turned off for one workspace (#716, ADR 0706): every feature (`"all"`) or the
# feature keys listed. Empty: no override.
type PlatformOff = Collection[str] | Literal["all"]
NO_PLATFORM_OVERRIDE: Final[frozenset[str]] = frozenset()


def platform_turns_off(feature: AIFeature, platform_off: PlatformOff) -> bool:
    """Does the platform override stop `feature`? (`"all"` is checked first: it is a `str`.)"""
    if isinstance(platform_off, str):
        return platform_off == MASTER_KEY
    return feature.value in platform_off


@dataclass(frozen=True, slots=True)
class CreditPause:
    """Why AI credits stop the workspace's metered features right now (#709). `exhausted` only
    when its credit policy pauses at 0; `cap_reached` whatever the at-zero mode."""

    exhausted: bool = False
    cap_reached: bool = False


@dataclass(frozen=True, slots=True)
class DeploymentSwitches:
    """The environment's switches (`Settings.ai_enabled` and one per feature)."""

    ai_enabled: bool
    features: Mapping[AIFeature, bool]
    # `AI_DEFAULT_MODE`: the most a feature may do here (`shadow` for the design-partner phase).
    default_mode: AIMode = AIMode.ON

    def allows(self, feature: AIFeature) -> bool:
        return self.ai_enabled and self.features.get(feature, True)

    def mode_for(self, feature: AIFeature) -> AIMode:
        return self.default_mode if self.allows(feature) else AIMode.OFF


@dataclass(frozen=True, slots=True)
class FeatureDecision:
    feature: AIFeature
    enabled: bool
    reason: FeatureReason
    # What the deployment allows; a workspace can only turn the feature on within this.
    deployment_enabled: bool
    # The workspace's own switch for the feature (True when never set).
    workspace_enabled: bool
    # Effective mode (ADR 0212): `enabled` is `mode is ON`.
    mode: AIMode = AIMode.ON
    # The most the deployment allows for this feature, and what the workspace asked for.
    deployment_mode: AIMode = AIMode.ON
    workspace_mode: AIMode = AIMode.ON

    @property
    def shadow(self) -> bool:
        return self.mode is AIMode.SHADOW


def _workspace_mode(key: str, workspace: Mapping[str, bool], modes: Mapping[str, AIMode]) -> AIMode:
    if not workspace.get(key, True):
        return AIMode.OFF
    return modes.get(key, AIMode.ON)


def decide(
    feature: AIFeature,
    deployment: DeploymentSwitches,
    workspace: Mapping[str, bool],
    *,
    modes: Mapping[str, AIMode] | None = None,
    paused: Collection[str] = frozenset(),
    credits_exhausted: bool = False,
    credits_cap_reached: bool = False,
    platform_off: PlatformOff = NO_PLATFORM_OVERRIDE,
) -> FeatureDecision:
    """The effective state of one feature. `workspace` maps setting keys to the stored switch and
    `modes` to the stored mode; a missing key means on (inherit the deployment). `paused` holds
    the feature keys a used-up `pause` allowance stops this month (ADR 0214); the switches'
    reasons come first. `credits_exhausted` / `credits_cap_reached` (#709) stop the features in
    `CREDIT_PAUSABLE`, after the switches and shadow and before the allowance. `platform_off`
    (#716) is what EximFlow turned off for the workspace (`"all"` or feature keys): it comes right
    after the deployment's switches, ahead of the workspace's own, and stops shadow too.

    A pause stops a feature that would be `on`. It does not stop shadow: shadow work is never
    billable and records no usage (ADR 0210 §9, ADR 0212), so it consumes no allowance."""
    stored = modes or {}
    master_mode = _workspace_mode(MASTER_KEY, workspace, stored)
    feature_mode = _workspace_mode(feature.value, workspace, stored)
    workspace_mode = stricter(master_mode, feature_mode)
    deployment_mode = deployment.mode_for(feature)
    if not deployment.ai_enabled or deployment.default_mode is AIMode.OFF:
        reason = FeatureReason.AI_OFF_FOR_DEPLOYMENT
    elif not deployment.features.get(feature, True):
        reason = FeatureReason.FEATURE_OFF_FOR_DEPLOYMENT
    elif platform_turns_off(feature, platform_off):
        reason = FeatureReason.PLATFORM_OVERRIDE
    elif master_mode is AIMode.OFF:
        reason = FeatureReason.AI_OFF_FOR_WORKSPACE
    elif feature_mode is AIMode.OFF:
        reason = FeatureReason.FEATURE_OFF_FOR_WORKSPACE
    elif deployment_mode is AIMode.SHADOW:
        reason = FeatureReason.SHADOW_FOR_DEPLOYMENT
    elif workspace_mode is AIMode.SHADOW:
        reason = FeatureReason.SHADOW_FOR_WORKSPACE
    elif credits_exhausted and feature.value in CREDIT_PAUSABLE:
        reason = FeatureReason.CREDITS_EXHAUSTED
    elif credits_cap_reached and feature.value in CREDIT_PAUSABLE:
        reason = FeatureReason.CREDITS_CAP_REACHED
    elif feature.value in paused:
        reason = FeatureReason.ALLOWANCE_EXHAUSTED
    else:
        reason = FeatureReason.ON
    mode = stricter(deployment_mode, workspace_mode)
    if reason is FeatureReason.PLATFORM_OVERRIDE:
        mode = AIMode.OFF  # platform says off means off: no shadow either
    elif mode is AIMode.SHADOW and feature not in SHADOW_FEATURES:
        mode, reason = AIMode.OFF, FeatureReason.SHADOW_UNSUPPORTED
    elif reason in PAUSE_REASONS:
        mode = AIMode.OFF
    return FeatureDecision(
        feature=feature,
        enabled=mode is AIMode.ON,
        reason=reason,
        deployment_enabled=deployment.allows(feature),
        workspace_enabled=workspace.get(feature.value, True),
        mode=mode,
        deployment_mode=deployment_mode,
        workspace_mode=workspace_mode,
    )


def credit_pause_reason(credits: CreditPause, paused: Collection[str]) -> FeatureReason | None:
    """Why usage limits (credits or a meter allowance) pause AI for the workspace, or None.

    Asks `decide` itself, with every switch on, about the features a limit can pause, so the answer
    is the reason `/ai/features` shows for them (one rule, #1030). Credit reasons win over the
    allowance, as in `decide`."""
    deployment = DeploymentSwitches(ai_enabled=True, features={})
    known = {f.value: f for f in AIFeature}
    candidates = sorted(CREDIT_PAUSABLE) + sorted(set(paused) - CREDIT_PAUSABLE)
    for key in candidates:
        feature = known.get(key)
        if feature is None:
            continue
        reason = decide(
            feature,
            deployment,
            {},
            paused=paused,
            credits_exhausted=credits.exhausted,
            credits_cap_reached=credits.cap_reached,
        ).reason
        if reason in PAUSE_REASONS:
            return reason
    return None


def master_decision(
    deployment: DeploymentSwitches,
    workspace: Mapping[str, bool],
    modes: Mapping[str, AIMode] | None = None,
    *,
    platform_off: PlatformOff = NO_PLATFORM_OVERRIDE,
) -> FeatureReason:
    """The workspace-wide "AI" switch: on, which side turned it off, or which side keeps it in
    shadow. EximFlow's override of all AI (#716) comes right after the deployment."""
    if not deployment.ai_enabled or deployment.default_mode is AIMode.OFF:
        return FeatureReason.AI_OFF_FOR_DEPLOYMENT
    if isinstance(platform_off, str) and platform_off == MASTER_KEY:
        return FeatureReason.PLATFORM_OVERRIDE
    master = _workspace_mode(MASTER_KEY, workspace, modes or {})
    if master is AIMode.OFF:
        return FeatureReason.AI_OFF_FOR_WORKSPACE
    if deployment.default_mode is AIMode.SHADOW:
        return FeatureReason.SHADOW_FOR_DEPLOYMENT
    if master is AIMode.SHADOW:
        return FeatureReason.SHADOW_FOR_WORKSPACE
    return FeatureReason.ON


def master_mode(
    deployment: DeploymentSwitches,
    workspace: Mapping[str, bool],
    modes: Mapping[str, AIMode] | None = None,
) -> AIMode:
    """The workspace-wide mode: the stricter of the deployment default and the `all` switch."""
    deployment_mode = deployment.default_mode if deployment.ai_enabled else AIMode.OFF
    return stricter(deployment_mode, _workspace_mode(MASTER_KEY, workspace, modes or {}))


def disabled_error(decision: FeatureDecision) -> AIFeatureDisabledError:
    """409 `ai_feature_disabled`: names the feature, why it is off and the manual way."""
    key = decision.feature.value
    if decision.reason in PAUSE_REASONS or decision.reason is FeatureReason.PLATFORM_OVERRIDE:
        template = decision.reason.value
    elif decision.mode is AIMode.SHADOW:
        template = "disabled_shadow"
    else:
        template = "disabled"
    message = copy.AI_FEATURE_ERRORS[template].format(
        name=copy.AI_FEATURE_NAMES[key], manual=copy.AI_FEATURE_MANUAL[key]
    )
    return AIFeatureDisabledError(key, decision.reason.value, message)
