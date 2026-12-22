"""Typed view of `tasks.yaml`: model price table, tier defaults and per-task routing.

Router extensions (ADR 0013 amendment, AG1.5):

- `family` groups models by who trained them (default: the provider). Second opinions and judges
  must come from another family than the model they check.
- `allowed_regions` lists where a model processes a request as we call it (`global` = wherever the
  provider routes it). A cell admits a candidate only when one of these is in its own
  `AI_ALLOWED_REGIONS` (empty = no residency restriction, development only).
- `batch_price_factor` marks models whose adapter can use the provider's batch API, and the share
  of the standard price a batch call costs (0.5 for Anthropic and OpenAI).
- `speech_models` are priced per audio minute and serve `transcribe` tasks only.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.core.ai_features import AIFeature
from app.core.config import REGION_PATTERN
from app.core.constants import ModelTier

TASKS_FILE = Path(__file__).resolve().parent / "tasks.yaml"
MILLION = Decimal(1_000_000)
GLOBAL_REGION = "global"

# Output schemas whose confidence rule `app.ai.router.escalation` knows.
ESCALATION_SCHEMAS = frozenset({"form_draft.v1", "document_reading.v1", "hs_suggestions.v1"})

type TaskMode = Literal["structured", "chat", "planner", "batch", "transcribe"]


def _region(value: str) -> str:
    if not REGION_PATTERN.match(value):
        raise ValueError(f"region {value!r}: lowercase letters, digits and '-' (e.g. 'eu', 'in')")
    return value


Region = Annotated[str, AfterValidator(_region)]


class ModelSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    # Who trained the model; second opinions and judges must come from another family.
    family: str | None = None
    input: Decimal = Field(ge=0)
    cached_input: Decimal = Field(ge=0)
    cache_write: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    supports_temperature: bool = False
    supports_images: bool = True
    # Native tool use through our adapter (`LLMProvider.stream_turn`); planner tasks only.
    supports_tools: bool = False
    # Where the provider processes our requests to this model (data residency, ADR 0069).
    allowed_regions: tuple[Region, ...] = (GLOBAL_REGION,)
    # Set when our adapter can use the provider's batch API: batch price = factor x standard.
    batch_price_factor: Decimal | None = Field(default=None, gt=0, le=1)
    price_verified: bool = True
    notes: str | None = None

    @property
    def model_family(self) -> str:
        return self.family or self.provider


class SpeechModelSpec(BaseModel):
    """A speech-to-text model (`transcribe` tasks), priced per minute of audio."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    family: str | None = None
    per_minute: Decimal = Field(ge=0)
    allowed_regions: tuple[Region, ...] = (GLOBAL_REGION,)
    price_verified: bool = True
    notes: str | None = None

    @property
    def model_family(self) -> str:
        return self.family or self.provider


class TierSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    primary: str
    fallbacks: tuple[str, ...] = ()


class EscalationSpec(BaseModel):
    """Retry a structured task once on a dearer tier when the cheap answer is not good enough
    (ADR 0013 Amendment 2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The tier tried once on escalation (frontier).
    tier: ModelTier
    # The escalation run's own cost ceiling.
    cost_ceiling_usd: Decimal = Field(gt=0)
    # Fields the model reports below this confidence are weak.
    min_confidence: Decimal = Field(ge=0, le=1)
    # Escalate when MORE than this many fields are weak.
    max_weak: int = Field(ge=0)
    # Keys that count as weak when the output does not answer them.
    required: tuple[str, ...] = ()


class TaskSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Quality tier for model defaults; `transcribe` tasks name their speech models instead.
    tier: ModelTier | None = None
    # The AI switch that governs this task (ADR 0080): while it is off, no call is made.
    feature: AIFeature | None = None
    # A shared task (e.g. a judge) runs under the switch of the feature that asked for it: the
    # caller names it on every call, and the router refuses the call without one.
    feature_from_caller: bool = False
    # `planner`: Purser's tool loop (ADR 0058); only models with `supports_tools` are candidates.
    # `batch`: structured output through the providers' batch APIs (submit now, collect later).
    # `transcribe`: speech to text through `SpeechToText` adapters.
    mode: TaskMode = "structured"
    prompt_version: str
    output_schema: str | None
    primary: str | None = None
    fallbacks: tuple[str, ...] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    effort: str | None = None
    max_tokens: int | None = Field(default=None, gt=0, le=128_000)
    timeout_s: float = Field(gt=0, le=600)
    second_opinion: bool = False
    second_opinion_model: str | None = None
    # The task judges or second-guesses another model's output: every call names the generator's
    # family (`exclude_family=`) and no candidate of that family is asked.
    exclude_family: bool = False
    cost_ceiling_usd: Decimal = Field(gt=0)
    # Bank account numbers / IBANs are redacted before a call unless the task reads them.
    allow_bank_details: bool = False
    # Retry once on a dearer tier when the answer fails the schema, is empty or too weak.
    escalation: EscalationSpec | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if (self.feature is None) == (not self.feature_from_caller):
            raise ValueError("a task names its feature or sets feature_from_caller (not both)")
        if self.mode in ("structured", "batch", "transcribe") and not self.output_schema:
            raise ValueError(f"{self.mode} tasks need an output_schema")
        if self.mode in ("chat", "planner") and (self.output_schema or self.second_opinion):
            raise ValueError(f"{self.mode} tasks have no output_schema or second opinion")
        if self.mode in ("batch", "transcribe") and self.second_opinion:
            raise ValueError(f"{self.mode} tasks have no second opinion")
        if self.feature_from_caller and self.mode not in ("structured", "batch"):
            raise ValueError("only structured and batch tasks take the caller's feature")
        if self.mode == "transcribe":
            if self.tier is not None or self.primary is None:
                raise ValueError("transcribe tasks name a primary speech model and no tier")
        else:
            if self.tier is None:
                raise ValueError(f"{self.mode} tasks need a tier")
            if self.max_tokens is None:
                raise ValueError(f"{self.mode} tasks need max_tokens")
        return self

    @property
    def token_limit(self) -> int:
        """`max_tokens` of a model task (every mode but `transcribe` has one)."""
        if self.max_tokens is None:
            raise ValueError("transcribe tasks have no token limit")
        return self.max_tokens


class RouterConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    models: dict[str, ModelSpec]
    speech_models: dict[str, SpeechModelSpec] = Field(default_factory=dict)
    tiers: dict[ModelTier, TierSpec]
    tasks: dict[str, TaskSpec]

    @model_validator(mode="after")
    def _references(self) -> Self:
        if overlap := self.models.keys() & self.speech_models.keys():
            raise ValueError(f"model ids used twice: {sorted(overlap)}")
        for tier, spec in self.tiers.items():
            for m in (spec.primary, *spec.fallbacks):
                if m not in self.models:
                    raise ValueError(f"tier {tier}: unknown model {m!r}")
        for name, task in self.tasks.items():
            if task.tier is not None and task.tier not in self.tiers:
                raise ValueError(f"task {name}: tier {task.tier} has no defaults")
            table = self.speech_models if task.mode == "transcribe" else self.models
            for m in self.candidates(name):
                if m not in table:
                    raise ValueError(f"task {name}: unknown model {m!r}")
            if task.escalation is not None:
                self._check_escalation(name, task, task.escalation)
            if task.second_opinion and self.second_opinion_model(name) is None:
                raise ValueError(f"task {name}: no second-opinion model from another family")
            if task.second_opinion_model and task.second_opinion_model not in self.models:
                raise ValueError(f"task {name}: unknown model {task.second_opinion_model!r}")
            if task.mode == "batch" and not any(
                self.models[m].batch_price_factor for m in self.candidates(name)
            ):
                raise ValueError(f"task {name}: no candidate supports batch mode")
            if task.exclude_family and len({self.family_of(m) for m in self.candidates(name)}) < 2:
                raise ValueError(f"task {name}: exclude_family needs candidates from two families")
        return self

    def _check_escalation(self, name: str, task: TaskSpec, spec: EscalationSpec) -> None:
        if task.mode != "structured":
            raise ValueError(f"task {name}: escalation needs a structured task")
        if spec.tier not in self.tiers:
            raise ValueError(f"task {name}: escalation tier {spec.tier} has no defaults")
        if task.output_schema not in ESCALATION_SCHEMAS:
            raise ValueError(f"task {name}: escalation does not support {task.output_schema}")
        if task.second_opinion:
            raise ValueError(f"task {name}: escalation and second_opinion cannot be combined")
        if set(self.escalation_candidates(name)) & set(self.candidates(name)):
            raise ValueError(f"task {name}: escalation tier shares a model with the task")

    def escalation_candidates(self, task_name: str) -> list[str]:
        """The escalation tier's primary then fallbacks (empty without an escalation)."""
        spec = self.task(task_name).escalation
        if spec is None or spec.tier not in self.tiers:
            return []
        tier = self.tiers[spec.tier]
        return list(dict.fromkeys((tier.primary, *tier.fallbacks)))

    def task(self, name: str) -> TaskSpec:
        try:
            return self.tasks[name]
        except KeyError:
            raise KeyError(f"unknown AI task {name!r}") from None

    def candidates(self, task_name: str) -> list[str]:
        """Primary then fallbacks, de-duplicated, in order."""
        task = self.task(task_name)
        tier = self.tiers[task.tier] if task.tier is not None else None
        primary = task.primary or (tier.primary if tier else None)
        fallbacks = (
            task.fallbacks if task.fallbacks is not None else (tier.fallbacks if tier else ())
        )
        ordered: list[str] = []
        for m in (primary, *fallbacks):
            if m is not None and m not in ordered:
                ordered.append(m)
        return ordered

    def family_of(self, model_id: str) -> str:
        """The family of an LLM or speech model id (KeyError when it is in neither table)."""
        if model_id in self.models:
            return self.models[model_id].model_family
        return self.speech_models[model_id].model_family

    def second_opinion_model(self, task_name: str, *, after: str | None = None) -> str | None:
        """The model for a second opinion on `after`'s answer (default: the primary's): the
        explicit `second_opinion_model` when it is of another family, else the first candidate
        of another family. None when there is none."""
        task = self.task(task_name)
        candidates = self.candidates(task_name)
        family = self.family_of(after or candidates[0])
        explicit = task.second_opinion_model
        if explicit and explicit in self.models and self.family_of(explicit) != family:
            return explicit
        for m in candidates:
            if self.family_of(m) != family:
                return m
        return None


def load_router_config(path: Path = TASKS_FILE) -> RouterConfig:
    raw = yaml.safe_load(path.read_text("utf-8"))
    return RouterConfig.model_validate(raw)


@lru_cache
def get_router_config() -> RouterConfig:
    return load_router_config()


# --- #683 template sample evals: `template_from_sample` may take a low-cost primary with one
# frontier escalation (its rule: `escalation.template_draft_reason`). The route itself switches in
# `tasks.yaml` only once a committed recording passes the `template_sample` gate.
ESCALATION_SCHEMAS = ESCALATION_SCHEMAS | {"template_draft.v1"}
# --- end

# --- ADR 0084 amendment 2: `hs_rank` may escalate like `hs_suggest`; still off in `tasks.yaml`.
ESCALATION_SCHEMAS = ESCALATION_SCHEMAS | {"hs_ranking.v1"}
# --- end
