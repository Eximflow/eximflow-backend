"""`ModelRouter` — every model call in EximFlow goes through here (BUILD_PROMPT §7, ADR 0013).

For a structured task:

1. Resolve the task (tasks.yaml), its prompt version and output schema; redact bank details unless
   the task may read them; count the run against the tenant's rate limit.
2. Try candidates in order (primary, then fallbacks), skipping providers that are not configured,
   whose circuit is open, or whose worst-case cost is over the task's ceiling. Before each call the
   tenant's daily budget must cover the worst case.
3. Validate the output against the Pydantic model. On failure, retry the same model once with the
   validation error; then fall back to the next model.
4. Optionally ask a second model from another provider; disagreement means review.
5. Return a `RouterResult`: `succeeded`, `needs_review` (models answered but no valid/agreed output)
   or `deferred` (nothing could be asked: providers down, rate limit, budget — re-queue later).

Model and provider failures never raise to callers. Every provider call writes an `llm_calls` row
under the run's `ai_runs` row and a tracing span. Requests carry no tools.

Extensions (ADR 0013 amendment, AG1.5):

- **Regions.** A candidate whose `allowed_regions` share none of the cell's `AI_ALLOWED_REGIONS`
  is skipped (`region_not_allowed`, in the result's attempts and the log). When no candidate is
  admitted the run ends `needs_review` with that reason, never sent elsewhere.
- **Families.** `exclude_family=` skips candidates of the family that produced what a judge or a
  second opinion checks (`same_family`); tasks marked `exclude_family` refuse a call without one.
  The built-in second opinion always comes from another family than the answer it checks.
- **Callers' features.** A shared task (`feature_from_caller`) runs under the switch the caller
  names; any task refuses with `AIFeatureDisabledError` before a row or a call when it is off.
- **Selectors.** `run` accepts a per-call `Literal`-narrowed subclass of the task's schema
  (`app/ai/router/selector.py`).
- **Batch** (`submit_batch` / `collect_batch`): structured tasks with `mode: batch` go through the
  providers' batch APIs at `batch_price_factor` of the price; one `ai_runs` row per item
  (`input_refs.mode = "batch"`), finished once when the results are collected.
- **Transcribe** (`transcribe`): speech to text through `SpeechToText` adapters, priced per minute.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from app.ai.prompts.registry import Prompt, PromptRegistry
from app.ai.router.batch import (
    MAX_BATCH_ITEMS,
    AudioInput,
    BatchAttempt,
    BatchInput,
    BatchTicket,
    BatchTicketItem,
    BatchTicketStatus,
)
from app.ai.router.budget import BudgetGuard
from app.ai.router.config import EscalationSpec, ModelSpec, RouterConfig, SpeechModelSpec, TaskSpec
from app.ai.router.costs import call_cost, estimate_max_cost, speech_cost
from app.ai.router.escalation import decide as decide_escalation
from app.ai.router.health import ProviderHealth
from app.ai.router.recording import AIRunRecorder, FeatureGate
from app.ai.router.redaction import RedactionResult, redact_text
from app.ai.router.selector import schema_root
from app.ai.schemas import resolve_output_schema
from app.ai.schemas.transcript import Transcript, TranscriptSegment
from app.clients.budget.base import BudgetStoreUnavailableError
from app.clients.llm.base import (
    BatchItem,
    BatchItemOutcome,
    BatchItemResult,
    BatchState,
    BatchSubmission,
    BatchSubmissionUnknownError,
    ContentPart,
    ImagePart,
    LLMMessage,
    LLMProvider,
    LLMProviderError,
    LLMRequest,
    LLMUsage,
    ProviderRefusalError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StreamEnd,
    StructuredResponse,
    TextDelta,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    ToolSpec,
    TurnEnd,
)
from app.clients.llmtrace.base import GenerationEvent, LLMTracer, NoopTracer
from app.clients.speech.base import SpeechToText, TranscriptionRequest, TranscriptionResponse
from app.core import clock, metrics
from app.core.ai_features import AIFeature, disabled_error
from app.core.constants import (
    SPEECH_TIER,
    AIRunStatus,
    LLMCallPurpose,
    LLMCallStatus,
    ModelTier,
    RunMode,
)
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.shadow import in_shadow
from app.core.tenancy import TenantContext
from app.schemas.ai_run import AIRunCreate, AIRunFinish, AIRunRef, LLMCallCreate

log = get_logger("ai.router")

# Fields that legitimately differ between two correct answers.
SECOND_OPINION_IGNORED_FIELDS = frozenset({"confidence", "evidence"})
DEFAULT_RETRY_AFTER_S = 60.0
# Grace on top of the task timeout before the router abandons a call the SDK didn't time out.
TIMEOUT_GRACE_S = 5.0
# Submitting or polling a batch is a few HTTP calls (an upload for OpenAI), however big the batch.
BATCH_CALL_TIMEOUT_S = 300.0
# `ai_runs.latency_ms` / `llm_calls.latency_ms` are int4; a batch collected weeks later is capped.
MAX_LATENCY_MS = 2_000_000_000

VALIDATION_FEEDBACK = (
    "Your previous reply did not match the required JSON schema. Validation errors:\n{errors}\n"
    "Reply again with only a JSON object that matches the schema."
)


class Reason:
    SUBMISSION_UNKNOWN = "submission_unknown"
    RATE_LIMITED = "rate_limited"
    BUDGET_EXHAUSTED = "budget_exhausted"
    BUDGET_STORE_UNAVAILABLE = "budget_store_unavailable"
    PROVIDERS_UNAVAILABLE = "providers_unavailable"
    NO_VALID_OUTPUT = "no_valid_output"
    OVER_COST_CEILING = "over_cost_ceiling"
    SECOND_OPINION_DISAGREES = "second_opinion_disagrees"
    SECOND_OPINION_UNAVAILABLE = "second_opinion_unavailable"
    STREAM_INTERRUPTED = "stream_interrupted"
    # Candidate checks that no retry can change (the run ends `needs_review`, not `deferred`).
    REGION_NOT_ALLOWED = "region_not_allowed"
    SAME_FAMILY = "same_family"
    NO_BATCH_SUPPORT = "no_batch_support"
    NO_ELIGIBLE_MODEL = "no_eligible_model"
    # Batch items the provider never ran, or whose results can no longer be fetched.
    BATCH_EXPIRED = "batch_expired"
    BATCH_CANCELED = "batch_canceled"
    BATCH_RESULTS_UNAVAILABLE = "batch_results_unavailable"
    BATCH_IN_PROGRESS = "batch_in_progress"
    # Why a low-cost answer was retried on the escalation tier (ADR 0013 Amendment 2).
    SCHEMA_FAILURE = "schema_failure"
    LOW_CONFIDENCE = "low_confidence"
    EMPTY_OUTPUT = "empty_output"
    UNAVAILABLE = "unavailable"


# A candidate skipped for one of these is never eligible for this run; when every candidate is,
# the run needs review instead of being re-queued.
PERMANENT_SKIPS = frozenset(
    {
        Reason.OVER_COST_CEILING,
        Reason.REGION_NOT_ALLOWED,
        Reason.SAME_FAMILY,
        Reason.NO_BATCH_SUPPORT,
    }
)


@dataclass(frozen=True, slots=True)
class RunContext:
    """Why a run happens. `input_refs` are ids/hashes of the inputs, never their content."""

    workflow: str
    node: str
    input_refs: Mapping[str, str] = field(default_factory=dict)
    shipment_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    model: str
    provider: str
    purpose: LLMCallPurpose
    status: LLMCallStatus | None  # None: skipped without a call
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class Escalation:
    """A low-cost run that was retried once on the escalation tier. `used`: the returned output
    came from the escalation run."""

    reason: str
    low_cost_run: AIRunRef
    frontier_run: AIRunRef
    used: bool


@dataclass(frozen=True, slots=True)
class RouterResult[T: BaseModel]:
    status: AIRunStatus
    output: T | None
    run: AIRunRef
    trace_id: str
    task: str
    prompt_version: str
    model: str | None = None
    provider: str | None = None
    usage: LLMUsage = field(default_factory=LLMUsage)
    cost_usd: Decimal = Decimal(0)
    latency_ms: int = 0
    attempts: tuple[Attempt, ...] = ()
    reason: str | None = None
    retry_after_s: float | None = None
    second_opinion_agrees: bool | None = None
    redactions: Mapping[str, int] = field(default_factory=dict)
    escalation: Escalation | None = None

    @property
    def ok(self) -> bool:
        return self.status is AIRunStatus.SUCCEEDED and self.output is not None


@dataclass
class _Run:
    ctx: TenantContext
    task_name: str
    task: TaskSpec
    prompt: Prompt
    ref: AIRunRef
    trace_id: str
    meta: RunContext
    started: float = field(default_factory=time.perf_counter)
    usage: LLMUsage = field(default_factory=LLMUsage)
    cost: Decimal = Decimal(0)
    calls: int = 0
    attempts: list[Attempt] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)
    answered: bool = False  # some model produced an answer (valid, invalid or refused)
    rejected: bool = False  # some provider rejected the request itself
    # The family whose models may not answer (judges, second opinions of another model).
    exclude_family: str | None = None
    # An escalation run's own ceiling and candidates (None: the task's).
    ceiling: Decimal | None = None
    candidate_ids: list[str] | None = None
    # Once a candidate has answered, do not try the next one (cheap fallbacks are for availability).
    stop_at_answer: bool = False

    def skip(self, model: str, provider: str, purpose: LLMCallPurpose, why: str) -> None:
        self.attempts.append(Attempt(model, provider, purpose, None, why))


def _blocked_reason(blocked: Mapping[str, int]) -> str:
    """Why no candidate was eligible: the single skip reason, or `no_eligible_model`."""
    return next(iter(blocked)) if len(blocked) == 1 else Reason.NO_ELIGIBLE_MODEL


class ModelRouter:
    def __init__(
        self,
        config: RouterConfig,
        providers: Mapping[str, LLMProvider],
        *,
        prompts: PromptRegistry,
        recorder: AIRunRecorder,
        budget: BudgetGuard,
        tracer: LLMTracer | None = None,
        health: ProviderHealth | None = None,
        redactor: Callable[[str], RedactionResult] = redact_text,
        features: FeatureGate | None = None,
        speech: Mapping[str, SpeechToText] | None = None,
        allowed_regions: Sequence[str] = (),
    ) -> None:
        self._config = config
        # AI switches (ADR 0080): a run of a task whose feature is off raises before any call.
        self._features = features
        self._providers = providers
        self._speech: Mapping[str, SpeechToText] = speech or {}
        # The cell's data-residency regions (AI_ALLOWED_REGIONS); empty = no restriction.
        self._regions = frozenset(allowed_regions)
        self._prompts = prompts
        self._recorder = recorder
        self._budget = budget
        self._tracer = tracer or NoopTracer()
        self._health = health or ProviderHealth()
        self._redact = redactor

    @property
    def config(self) -> RouterConfig:
        return self._config

    def resolve_feature(self, task_name: str, feature: AIFeature | None = None) -> AIFeature:
        """The AI switch a call of this task runs under: the task's own, or for a shared task
        (`feature_from_caller`) the one the caller names. A fixed task refuses another one."""
        task = self._config.task(task_name)
        if task.feature_from_caller:
            if feature is None:
                raise ValueError(f"task {task_name} runs under the caller's feature: pass feature=")
            return AIFeature(feature)
        assert task.feature is not None  # TaskSpec guarantees one of the two
        if feature is not None and feature != task.feature:
            raise ValueError(f"task {task_name} runs under {task.feature}, not {feature}")
        return task.feature

    async def require_feature(
        self, ctx: TenantContext, task_name: str, feature: AIFeature | None = None
    ) -> AIFeature:
        """Raise `AIFeatureDisabledError` when the task's AI feature is off for the workspace.
        Callers check the switch first and take the manual path; this is the backstop that keeps
        a missed check from reaching a model (no `ai_runs` row, no provider call)."""
        resolved = self.resolve_feature(task_name, feature)
        if self._features is None:
            return resolved
        decision = await self._features.feature_decision(ctx, resolved)
        if decision.enabled:
            return resolved
        # Shadow mode (ADR 0212): only a job running in shadow for this feature may call a model.
        if decision.shadow and in_shadow(resolved):
            return resolved
        raise disabled_error(decision)

    def _check_output_type(
        self, task_name: str, task: TaskSpec, output_type: type[BaseModel]
    ) -> None:
        assert task.output_schema is not None
        if resolve_output_schema(task.output_schema) is not schema_root(output_type):
            raise TypeError(f"task {task_name} produces {task.output_schema}, not {output_type}")

    def _check_family(self, task_name: str, task: TaskSpec, exclude_family: str | None) -> None:
        if exclude_family is None:
            if task.exclude_family:
                raise ValueError(
                    f"task {task_name} checks another model's output: pass exclude_family= "
                    "(the generator's family); a same-family judge is refused"
                )
            return
        known = {m.model_family for m in self._config.models.values()}
        known |= {m.model_family for m in self._config.speech_models.values()}
        if exclude_family not in known:
            raise ValueError(f"unknown model family {exclude_family!r}")

    # ------------------------------------------------------------------ structured

    async def run[T: BaseModel](
        self,
        ctx: TenantContext,
        task_name: str,
        *,
        messages: Sequence[LLMMessage],
        output_type: type[T],
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None = None,
        feature: AIFeature | None = None,
        exclude_family: str | None = None,
        required: Collection[str] = (),
    ) -> RouterResult[T]:
        """`output_type` is the task's schema, or a selector's per-call narrowing of it.
        `feature` names the switch of a shared task; `exclude_family` keeps the family that
        produced what this call checks from answering it. `required` names keys that count as weak
        when absent, for tasks with an `escalation` (ignored otherwise)."""
        task = self._config.task(task_name)
        if task.mode != "structured" or task.output_schema is None:
            raise ValueError(f"task {task_name} is not a structured task")
        self._check_output_type(task_name, task, output_type)
        self._check_family(task_name, task, exclude_family)
        await self.require_feature(ctx, task_name, feature)
        prompt = self._prompt(task_name, task)
        system = prompt.render(prompt_vars)
        state = await self._start(ctx, task_name, task, prompt, meta)
        state.exclude_family = exclude_family
        state.stop_at_answer = task.escalation is not None
        result = await self._run_once(state, system, messages, output_type)
        spec = task.escalation
        reason = self._escalation_reason(result, spec, required) if spec is not None else None
        if reason is None:
            await self._finish_result(state, result)
            return result
        assert spec is not None
        await self._finish_result(
            state,
            result,
            reason=f"escalated:{reason}" if result.status is AIRunStatus.SUCCEEDED else None,
        )
        refs = {
            **meta.input_refs,
            "escalated_from": str(state.ref.id),
            "escalation_reason": reason,
        }
        second = await self._start(
            ctx,
            task_name,
            task,
            prompt,
            replace(meta, input_refs=refs),
            tier=spec.tier,
            ceiling=spec.cost_ceiling_usd,
            candidates=self._config.escalation_candidates(task_name),
        )
        second.exclude_family = exclude_family
        metrics.record_ai_escalation(task=task_name, reason=reason)
        escalated = await self._run_once(second, system, messages, output_type)
        await self._finish_result(second, escalated)
        return self._combine(result, escalated, reason)

    async def _run_once[T: BaseModel](
        self, state: _Run, system: str, messages: Sequence[LLMMessage], output_type: type[T]
    ) -> RouterResult[T]:
        prepared = self._prepare(state, messages)
        try:
            return await self._structured(state, system, prepared, output_type)
        except BaseException:
            await self._finish(state, AIRunStatus.FAILED, error="router error")
            raise

    async def _finish_result(
        self, state: _Run, result: RouterResult[Any], *, reason: str | None = None
    ) -> None:
        await self._finish(
            state,
            result.status,
            reason=reason or result.reason,
            model=result.model,
            provider=result.provider,
            output=result.output.model_dump(mode="json") if result.output is not None else None,
        )

    def _escalation_reason(
        self, result: RouterResult[Any], spec: EscalationSpec, required: Collection[str]
    ) -> str | None:
        """Why this low-cost result is retried on the escalation tier; None when it stands."""
        if result.status is AIRunStatus.SUCCEEDED:
            return decide_escalation(spec, result.output, required) if result.output else None
        if result.status is AIRunStatus.NEEDS_REVIEW:
            if result.reason == Reason.NO_VALID_OUTPUT:
                return Reason.SCHEMA_FAILURE
            if result.reason in (*PERMANENT_SKIPS, Reason.NO_ELIGIBLE_MODEL):
                return Reason.UNAVAILABLE
            return None
        if result.status is AIRunStatus.DEFERRED and result.reason == Reason.PROVIDERS_UNAVAILABLE:
            return Reason.UNAVAILABLE
        return None  # rate limit, budget: waiting fixes those, a dearer model does not

    def _combine[T: BaseModel](
        self, low: RouterResult[T], high: RouterResult[T], reason: str
    ) -> RouterResult[T]:
        """The result to return: the escalation's when `ok`, else the low-cost one when `ok`,
        else the escalation's. Cost, usage, latency and attempts cover both runs."""
        use_high = high.ok or not low.ok
        chosen = high if use_high else low
        return replace(
            chosen,
            usage=low.usage + high.usage,
            cost_usd=low.cost_usd + high.cost_usd,
            latency_ms=low.latency_ms + high.latency_ms,
            attempts=(*low.attempts, *high.attempts),
            escalation=Escalation(reason, low.run, high.run, used=use_high),
        )

    async def _structured[T: BaseModel](
        self, state: _Run, system: str, messages: tuple[LLMMessage, ...], output_type: type[T]
    ) -> RouterResult[T]:
        gate = await self._gate(state)
        if gate is not None:
            return self._result(state, AIRunStatus.DEFERRED, None, reason=gate[0], retry=gate[1])

        candidates = (
            state.candidate_ids
            if state.candidate_ids is not None
            else self._config.candidates(state.task_name)
        )
        winner: StructuredResponse[T] | None = None
        blocked: dict[str, int] = {}
        for index, model_id in enumerate(candidates):
            purpose = LLMCallPurpose.PRIMARY if index == 0 else LLMCallPurpose.FALLBACK
            check = await self._check_candidate(state, model_id, purpose, system, messages)
            if check in PERMANENT_SKIPS:
                blocked[check] = blocked.get(check, 0) + 1
                continue
            if check == Reason.BUDGET_EXHAUSTED:
                return self._result(
                    state,
                    AIRunStatus.DEFERRED,
                    None,
                    reason=Reason.BUDGET_EXHAUSTED,
                    retry=DEFAULT_RETRY_AFTER_S,
                )
            if check is not None:
                continue
            winner = await self._ask(state, model_id, purpose, system, messages, output_type)
            if winner is not None or (state.stop_at_answer and state.answered):
                break

        if winner is None or winner.parsed is None:
            if sum(blocked.values()) == len(candidates):
                reason = _blocked_reason(blocked)
                return self._result(state, AIRunStatus.NEEDS_REVIEW, None, reason=reason)
            if not state.answered and not state.rejected:
                return self._result(
                    state,
                    AIRunStatus.DEFERRED,
                    None,
                    reason=Reason.PROVIDERS_UNAVAILABLE,
                    retry=self._retry_after(candidates),
                )
            return self._result(
                state, AIRunStatus.NEEDS_REVIEW, None, reason=Reason.NO_VALID_OUTPUT
            )

        agrees: bool | None = None
        status: AIRunStatus = AIRunStatus.SUCCEEDED
        review_reason: str | None = None
        if state.task.second_opinion:
            agrees = await self._second_opinion(state, winner, system, messages, output_type)
            if agrees is None:
                status, review_reason = AIRunStatus.NEEDS_REVIEW, Reason.SECOND_OPINION_UNAVAILABLE
            elif not agrees:
                status, review_reason = AIRunStatus.NEEDS_REVIEW, Reason.SECOND_OPINION_DISAGREES
        return self._result(
            state,
            status,
            winner.parsed,
            reason=review_reason,
            model=winner.model,
            provider=winner.provider,
            agrees=agrees,
        )

    async def _ask[T: BaseModel](
        self,
        state: _Run,
        model_id: str,
        purpose: LLMCallPurpose,
        system: str,
        messages: tuple[LLMMessage, ...],
        output_type: type[T],
    ) -> StructuredResponse[T] | None:
        """One model: a call, and one retry carrying the validation error if the output is bad."""
        first = await self._call_structured(state, model_id, purpose, system, messages, output_type)
        if first is None or first.parsed is not None:
            return first
        retry_messages = (
            *messages,
            LLMMessage.assistant(first.raw_text or "(empty reply)"),
            LLMMessage.user(VALIDATION_FEEDBACK.format(errors=first.validation_error)),
        )
        if not await self._affordable(state, model_id, system, retry_messages):
            return None
        second = await self._call_structured(
            state, model_id, LLMCallPurpose.VALIDATION_RETRY, system, retry_messages, output_type
        )
        return second if second is not None and second.parsed is not None else None

    async def _second_opinion[T: BaseModel](
        self,
        state: _Run,
        primary: StructuredResponse[T],
        system: str,
        messages: tuple[LLMMessage, ...],
        output_type: type[T],
    ) -> bool | None:
        # Another family than the answer it checks, even when a fallback gave that answer.
        model_id = self._config.second_opinion_model(state.task_name, after=primary.model)
        if model_id is None:
            return None
        purpose = LLMCallPurpose.SECOND_OPINION
        if await self._check_candidate(state, model_id, purpose, system, messages) is not None:
            return None
        other = await self._ask(state, model_id, purpose, system, messages, output_type)
        if other is None or other.parsed is None or primary.parsed is None:
            return None
        return outputs_agree(primary.parsed, other.parsed)

    async def _call_structured[T: BaseModel](
        self,
        state: _Run,
        model_id: str,
        purpose: LLMCallPurpose,
        system: str,
        messages: tuple[LLMMessage, ...],
        output_type: type[T],
    ) -> StructuredResponse[T] | None:
        spec = self._config.models[model_id]
        provider = self._providers[spec.provider]
        request = self._request(state, model_id, spec, system, messages)
        started = time.perf_counter()
        try:
            async with asyncio.timeout(state.task.timeout_s + TIMEOUT_GRACE_S):
                response = await provider.complete_structured(request, output_type)
        except Exception as exc:  # noqa: BLE001 - model failures never reach callers
            await self._failed_call(state, spec, model_id, purpose, exc, _ms(started))
            return None
        self._health.record_success(spec.provider)
        state.answered = True
        status = LLMCallStatus.OK if response.parsed is not None else LLMCallStatus.INVALID_OUTPUT
        await self._record_call(
            state,
            spec,
            model_id,
            purpose,
            status,
            response.usage,
            response.latency_ms,
            request_id=response.request_id,
            error=response.validation_error,
            output=response.raw_text,
        )
        return response

    # ------------------------------------------------------------------ chat

    def stream_chat(
        self,
        ctx: TenantContext,
        task_name: str,
        *,
        messages: Sequence[LLMMessage],
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None = None,
    ) -> ChatStream:
        """Stream a chat answer (Purser). Iterate for text; `result` is set when it ends.

        Falls back to the next model only before the first token; a stream cut mid-answer ends
        with `needs_review` (the partial text is what the user saw).
        """
        task = self._config.task(task_name)
        if task.mode != "chat":
            raise ValueError(f"task {task_name} is not a chat task")
        return ChatStream(self, ctx, task_name, task, list(messages), meta, prompt_vars)

    async def _chat(self, stream: ChatStream) -> AsyncIterator[str]:
        task = stream.task
        await self.require_feature(stream.ctx, stream.task_name)
        prompt = self._prompt(stream.task_name, task)
        system = prompt.render(stream.prompt_vars)
        state = await self._start(stream.ctx, stream.task_name, task, prompt, stream.meta)
        messages = self._prepare(state, stream.messages)
        try:
            gate = await self._gate(state)
            if gate is not None:
                stream.result = self._result(
                    state, AIRunStatus.DEFERRED, None, reason=gate[0], retry=gate[1]
                )
            else:
                async for text in self._chat_candidates(state, stream, system, messages):
                    yield text
        except BaseException:
            await self._finish(state, AIRunStatus.FAILED, error="router error")
            raise
        result = stream.result
        assert result is not None
        await self._finish(
            state, result.status, reason=result.reason, model=result.model, provider=result.provider
        )

    async def _chat_candidates(
        self, state: _Run, stream: ChatStream, system: str, messages: tuple[LLMMessage, ...]
    ) -> AsyncIterator[str]:
        candidates = self._config.candidates(state.task_name)
        blocked: dict[str, int] = {}
        for model_id in candidates:
            purpose = LLMCallPurpose.CHAT
            check = await self._check_candidate(state, model_id, purpose, system, messages)
            if check == Reason.BUDGET_EXHAUSTED:
                stream.result = self._result(
                    state, AIRunStatus.DEFERRED, None, reason=check, retry=DEFAULT_RETRY_AFTER_S
                )
                return
            if check in PERMANENT_SKIPS:
                blocked[check] = blocked.get(check, 0) + 1
                continue
            if check is not None:
                continue
            spec = self._config.models[model_id]
            request = self._request(state, model_id, spec, system, messages)
            started = time.perf_counter()
            emitted = False
            try:
                async with asyncio.timeout(state.task.timeout_s + TIMEOUT_GRACE_S):
                    async for event in self._providers[spec.provider].stream_text(request):
                        if isinstance(event, TextDelta):
                            emitted = True
                            yield event.text
                        elif isinstance(event, StreamEnd):
                            self._health.record_success(spec.provider)
                            state.answered = True
                            await self._record_call(
                                state,
                                spec,
                                model_id,
                                purpose,
                                LLMCallStatus.OK,
                                event.usage,
                                event.latency_ms,
                                request_id=event.request_id,
                            )
            except Exception as exc:  # noqa: BLE001 - model failures never reach callers
                await self._failed_call(state, spec, model_id, purpose, exc, _ms(started))
                if emitted:
                    stream.result = self._result(
                        state,
                        AIRunStatus.NEEDS_REVIEW,
                        None,
                        reason=Reason.STREAM_INTERRUPTED,
                        model=model_id,
                        provider=spec.provider,
                    )
                    return
                continue
            stream.result = self._result(
                state, AIRunStatus.SUCCEEDED, None, model=model_id, provider=spec.provider
            )
            return
        if candidates and sum(blocked.values()) == len(candidates):
            stream.result = self._result(
                state, AIRunStatus.NEEDS_REVIEW, None, reason=_blocked_reason(blocked)
            )
        elif not state.answered and not state.rejected:
            stream.result = self._result(
                state,
                AIRunStatus.DEFERRED,
                None,
                reason=Reason.PROVIDERS_UNAVAILABLE,
                retry=self._retry_after(candidates),
            )
        else:
            stream.result = self._result(
                state, AIRunStatus.NEEDS_REVIEW, None, reason=Reason.NO_VALID_OUTPUT
            )

    # ------------------------------------------------------------------ planner (Purser)

    def plan_turn(
        self,
        ctx: TenantContext,
        task_name: str,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolSpec],
        tools_enabled: bool,
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None = None,
    ) -> PlannerStream:
        """One planner step (ADR 0058): stream text, then `result` holds the tool calls the
        model asked for. The router never runs a tool; the caller decides. Only `planner` tasks
        and models with `supports_tools` take this path. Falls back before the first token."""
        task = self._config.task(task_name)
        if task.mode != "planner":
            raise ValueError(f"task {task_name} is not a planner task")
        return PlannerStream(
            self,
            ctx,
            task_name,
            task,
            list(messages),
            tuple(tools),
            tools_enabled,
            meta,
            prompt_vars,
        )

    async def _plan(self, stream: PlannerStream) -> AsyncIterator[str]:
        await self.require_feature(stream.ctx, stream.task_name)
        prompt = self._prompt(stream.task_name, stream.task)
        system = prompt.render(stream.prompt_vars)
        state = await self._start(stream.ctx, stream.task_name, stream.task, prompt, stream.meta)
        stream.run = state.ref
        messages = self._prepare(state, stream.messages)
        try:
            gate = await self._gate(state)
            if gate is not None:
                stream.result = self._turn_result(state, AIRunStatus.DEFERRED, None, gate)
            else:
                async for text in self._plan_candidates(state, stream, system, messages):
                    yield text
        except BaseException:
            await self._finish(state, AIRunStatus.FAILED, error="router error")
            raise
        result = stream.result
        assert result is not None
        await self._finish(
            state,
            result.status,
            reason=result.reason,
            model=result.model,
            provider=result.provider,
            output=(
                {"tool_calls": [{"name": c.name} for c in result.tool_calls]}
                if result.status is AIRunStatus.SUCCEEDED
                else None
            ),
        )

    async def _plan_candidates(
        self, state: _Run, stream: PlannerStream, system: str, messages: tuple[LLMMessage, ...]
    ) -> AsyncIterator[str]:
        candidates = [
            m
            for m in self._config.candidates(state.task_name)
            if self._config.models[m].supports_tools
        ]
        blocked: dict[str, int] = {}
        for model_id in candidates:
            purpose = LLMCallPurpose.CHAT
            check = await self._check_candidate(state, model_id, purpose, system, messages)
            if check == Reason.BUDGET_EXHAUSTED:
                stream.result = self._turn_result(
                    state, AIRunStatus.DEFERRED, None, (check, DEFAULT_RETRY_AFTER_S)
                )
                return
            if check in PERMANENT_SKIPS:
                blocked[check] = blocked.get(check, 0) + 1
                continue
            if check is not None:
                continue
            spec = self._config.models[model_id]
            request = self._request(state, model_id, spec, system, messages)
            started = time.perf_counter()
            emitted = False
            end: TurnEnd | None = None
            try:
                async with asyncio.timeout(state.task.timeout_s + TIMEOUT_GRACE_S):
                    async for event in self._providers[spec.provider].stream_turn(
                        request, stream.tools, tools_enabled=stream.tools_enabled
                    ):
                        if isinstance(event, TextDelta):
                            emitted = True
                            yield event.text
                        else:
                            end = event
                            self._health.record_success(spec.provider)
                            state.answered = True
                            await self._record_call(
                                state,
                                spec,
                                model_id,
                                purpose,
                                LLMCallStatus.OK,
                                event.usage,
                                event.latency_ms,
                                request_id=event.request_id,
                            )
            except Exception as exc:  # noqa: BLE001 - model failures never reach callers
                await self._failed_call(state, spec, model_id, purpose, exc, _ms(started))
                if emitted:
                    stream.result = self._turn_result(
                        state,
                        AIRunStatus.NEEDS_REVIEW,
                        None,
                        (Reason.STREAM_INTERRUPTED, None),
                        model=model_id,
                        provider=spec.provider,
                    )
                    return
                continue
            if end is None:  # pragma: no cover - adapters always end a turn
                continue
            stream.result = self._turn_result(
                state, AIRunStatus.SUCCEEDED, end, None, model=model_id, provider=spec.provider
            )
            return
        if candidates and sum(blocked.values()) == len(candidates):
            stream.result = self._turn_result(
                state, AIRunStatus.NEEDS_REVIEW, None, (_blocked_reason(blocked), None)
            )
        elif not state.answered and not state.rejected:
            stream.result = self._turn_result(
                state,
                AIRunStatus.DEFERRED,
                None,
                (Reason.PROVIDERS_UNAVAILABLE, self._retry_after(candidates or [])),
            )
        else:
            stream.result = self._turn_result(
                state, AIRunStatus.NEEDS_REVIEW, None, (Reason.NO_VALID_OUTPUT, None)
            )

    def _turn_result(
        self,
        state: _Run,
        status: AIRunStatus,
        end: TurnEnd | None,
        why: tuple[str, float | None] | None,
        *,
        model: str | None = None,
        provider: str | None = None,
    ) -> TurnResult:
        return TurnResult(
            status=status,
            run=state.ref,
            model=model,
            provider=provider,
            usage=state.usage,
            cost_usd=state.cost,
            tool_calls=end.tool_calls if end is not None else (),
            assistant=end.assistant if end is not None else None,
            stop_reason=end.stop_reason if end is not None else None,
            reason=why[0] if why else None,
            retry_after_s=why[1] if why else None,
            redactions=dict(state.redactions),
        )

    # ------------------------------------------------------------------ batch

    async def submit_batch(
        self,
        ctx: TenantContext,
        task_name: str,
        *,
        items: Sequence[BatchInput],
        output_type: type[BaseModel],
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None = None,
        feature: AIFeature | None = None,
        exclude_family: str | None = None,
    ) -> BatchTicket:
        """Send a `batch` task's items to one provider's batch API (one tenant, one model).

        Refuses with `AIFeatureDisabledError` before any row or call when the feature is off.
        Otherwise writes one `ai_runs` row per item (`input_refs.mode = "batch"`), then tries the
        candidates that support batch mode in order. The ticket says what happened; keep it and
        pass it to `collect_batch`. Nothing raises for provider failures: a ticket that is not
        `submitted` has already finished every run (`deferred` or `needs_review`).
        """
        task = self._config.task(task_name)
        if task.mode != "batch":
            raise ValueError(f"task {task_name} is not a batch task")
        self._check_output_type(task_name, task, output_type)
        self._check_family(task_name, task, exclude_family)
        if not items:
            raise ValueError("a batch needs at least one item")
        if len(items) > MAX_BATCH_ITEMS:
            raise ValueError(f"{len(items)} items; submit at most {MAX_BATCH_ITEMS} per batch")
        if len({item.key for item in items}) != len(items):
            raise ValueError("batch item keys must be unique")
        resolved = await self.require_feature(ctx, task_name, feature)
        prompt = self._prompt(task_name, task)
        system = prompt.render(prompt_vars)
        batch_ref = new_id()
        submitted_at = clock.now()
        entries: list[tuple[BatchInput, _Run, tuple[LLMMessage, ...]]] = []
        for item in items:
            refs = {
                **meta.input_refs,
                **item.input_refs,
                "mode": RunMode.BATCH.value,
                "batch_ref": str(batch_ref),
            }
            item_meta = RunContext(
                meta.workflow, meta.node, refs, item.shipment_id or meta.shipment_id
            )
            state = await self._start(ctx, task_name, task, prompt, item_meta)
            state.exclude_family = exclude_family
            entries.append((item, state, self._prepare(state, item.messages)))
        try:
            outcome = await self._submit(entries, system, output_type)
        except BaseException:
            for _, state, _ in entries:
                await self._finish(state, AIRunStatus.FAILED, error="router error")
            raise
        status, reason, retry, submission, purpose = outcome
        if status != "submitted":
            run_status = AIRunStatus.DEFERRED if status == "deferred" else AIRunStatus.NEEDS_REVIEW
            for _, state, _ in entries:
                await self._finish(state, run_status, reason=reason)
        first = entries[0][1]
        return BatchTicket(
            batch_ref=batch_ref,
            task=task_name,
            feature=resolved,
            workflow=meta.workflow,
            node=meta.node,
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            status=status,
            submitted_at=submitted_at,
            items=tuple(
                BatchTicketItem(
                    key=item.key,
                    custom_id=state.ref.id.hex,
                    run_id=state.ref.id,
                    run_created_at=state.ref.created_at,
                    trace_id=state.trace_id,
                    calls_before=state.calls,
                    redactions=dict(state.redactions),
                )
                for item, state, _ in entries
            ),
            provider=submission.provider if submission else None,
            model=submission.model if submission else None,
            purpose=purpose,
            batch_id=submission.batch_id if submission else None,
            reason=reason,
            retry_after_s=retry,
            attempts=tuple(
                BatchAttempt(
                    model=a.model,
                    provider=a.provider,
                    purpose=a.purpose,
                    status=a.status,
                    detail=a.detail,
                )
                for a in first.attempts
            ),
        )

    async def _submit(
        self,
        entries: Sequence[tuple[BatchInput, _Run, tuple[LLMMessage, ...]]],
        system: str,
        output_type: type[BaseModel],
    ) -> tuple[
        BatchTicketStatus, str | None, float | None, BatchSubmission | None, LLMCallPurpose | None
    ]:
        first = entries[0][1]
        gate = await self._gate(first)  # one submission counts once against the rate limit
        if gate is not None:
            return "deferred", gate[0], gate[1], None, None
        candidates = self._config.candidates(first.task_name)
        blocked: dict[str, int] = {}
        for index, model_id in enumerate(candidates):
            purpose = LLMCallPurpose.PRIMARY if index == 0 else LLMCallPurpose.FALLBACK
            check = await self._check_batch_candidate(entries, model_id, purpose, system)
            if check == Reason.BUDGET_EXHAUSTED:
                return "deferred", check, DEFAULT_RETRY_AFTER_S, None, None
            if check in PERMANENT_SKIPS:
                blocked[check] = blocked.get(check, 0) + 1
                continue
            if check is not None:
                continue
            spec = self._config.models[model_id]
            requests = [
                BatchItem(state.ref.id.hex, self._request(state, model_id, spec, system, prepared))
                for _, state, prepared in entries
            ]
            started = time.perf_counter()
            try:
                async with asyncio.timeout(BATCH_CALL_TIMEOUT_S):
                    submission = await self._providers[spec.provider].submit_batch(
                        requests, output_type
                    )
            except Exception as exc:  # noqa: BLE001 - model failures never reach callers
                if not isinstance(exc, ProviderRejectedError | ProviderRefusalError):
                    self._health.record_failure(spec.provider)
                for _, state, _ in entries:
                    await self._failed_call(
                        state, spec, model_id, purpose, exc, _ms(started), count_health=False
                    )
                if isinstance(exc, BatchSubmissionUnknownError | TimeoutError):
                    return "needs_review", Reason.SUBMISSION_UNKNOWN, None, None, None
                continue
            self._health.record_success(spec.provider)
            return "submitted", None, None, submission, purpose
        if sum(blocked.values()) == len(candidates):
            return "needs_review", _blocked_reason(blocked), None, None, None
        if not first.rejected:
            return (
                "deferred",
                Reason.PROVIDERS_UNAVAILABLE,
                self._retry_after(candidates),
                None,
                None,
            )
        return "needs_review", Reason.NO_VALID_OUTPUT, None, None, None

    async def _check_batch_candidate(
        self,
        entries: Sequence[tuple[BatchInput, _Run, tuple[LLMMessage, ...]]],
        model_id: str,
        purpose: LLMCallPurpose,
        system: str,
    ) -> str | None:
        """`_check_candidate` for a whole batch: every item's run records the same skip."""
        spec = self._config.models[model_id]
        states = [state for _, state, _ in entries]
        configured = spec.provider in self._providers
        why = self._admission(states[0], model_id, spec, purpose, configured=configured)
        if why is not None:
            for state in states[1:]:
                state.skip(model_id, spec.provider, purpose, why)
            return why
        why = await self._batch_limits(entries, spec, system)
        if why is not None:
            for state in states:
                state.skip(model_id, spec.provider, purpose, why)
        return why

    async def _batch_limits(
        self,
        entries: Sequence[tuple[BatchInput, _Run, tuple[LLMMessage, ...]]],
        spec: ModelSpec,
        system: str,
    ) -> str | None:
        if spec.batch_price_factor is None:
            return Reason.NO_BATCH_SUPPORT
        if not spec.supports_images and any(
            isinstance(p, ImagePart) for _, _, msgs in entries for m in msgs for p in m.parts
        ):
            return "no_image_support"
        total = Decimal(0)
        for _, state, prepared in entries:
            estimate = self._estimate(state, spec, system, prepared, batch=True)
            if estimate > state.task.cost_ceiling_usd:
                return Reason.OVER_COST_CEILING
            total += estimate
        try:
            # The whole batch's worst case must fit today's budget before anything is sent.
            if not await self._budget.can_spend(entries[0][1].ctx.tenant_id, total):
                return Reason.BUDGET_EXHAUSTED
        except BudgetStoreUnavailableError:
            return Reason.BUDGET_EXHAUSTED
        return None

    async def collect_batch[T: BaseModel](
        self, ctx: TenantContext, ticket: BatchTicket, *, output_type: type[T]
    ) -> BatchCollection[T]:
        """Poll a submitted batch. Until it has ended: `done` False, nothing written. Once ended:
        every item's run finished (exactly once, even if two workers collect) with its own
        `llm_calls` row at the batch price, and its result under the caller's key.

        No feature check here: the models already ran and were paid for; collecting records
        that. Callers re-check the switch before they act on the outputs.
        """
        if ticket.status != "submitted" or ticket.batch_id is None or ticket.model is None:
            raise ValueError(f"batch {ticket.batch_ref} was not submitted; nothing to collect")
        task = self._config.task(ticket.task)
        self._check_output_type(ticket.task, task, output_type)
        spec = self._config.models[ticket.model]
        provider = self._providers.get(spec.provider)
        if provider is None:
            return BatchCollection(
                False, reason="not_configured", retry_after_s=DEFAULT_RETRY_AFTER_S
            )
        try:
            async with asyncio.timeout(BATCH_CALL_TIMEOUT_S):
                poll = await provider.collect_batch(ticket.batch_id, ticket.model, output_type)
        except ProviderRejectedError as exc:
            # The provider no longer knows the batch or its results expired: re-queue the items.
            lost = BatchItemResult[T]("", BatchItemOutcome.FAILED, error=exc)
            results = {
                item.key: await self._settle(ctx, ticket, item, spec, lost, lost_results=True)
                for item in ticket.items
            }
            return BatchCollection(True, results)
        except Exception:  # noqa: BLE001 - polling failures are retried later
            log.warning("ai_batch_poll_failed", task=ticket.task, batch=str(ticket.batch_ref))
            return BatchCollection(
                False, reason=Reason.PROVIDERS_UNAVAILABLE, retry_after_s=DEFAULT_RETRY_AFTER_S
            )
        if poll.state is BatchState.IN_PROGRESS:
            return BatchCollection(
                False, reason=Reason.BATCH_IN_PROGRESS, retry_after_s=DEFAULT_RETRY_AFTER_S
            )
        self._health.record_success(spec.provider)
        reported = {r.custom_id: r for r in poll.results}
        settled: dict[str, RouterResult[T]] = {}
        for item in ticket.items:
            outcome = reported.get(item.custom_id) or BatchItemResult[T](
                item.custom_id, poll.missing, error=poll.missing_error
            )
            settled[item.key] = await self._settle(ctx, ticket, item, spec, outcome)
        return BatchCollection(True, settled)

    async def _settle[T: BaseModel](
        self,
        ctx: TenantContext,
        ticket: BatchTicket,
        item: BatchTicketItem,
        spec: ModelSpec,
        outcome: BatchItemResult[T],
        *,
        lost_results: bool = False,
    ) -> RouterResult[T]:
        """Finish one item's run from its batch result; write its call only if this collector
        finished the run (a second collector returns the same result and writes nothing)."""
        assert ticket.model is not None
        assert ticket.purpose is not None
        task = self._config.task(ticket.task)
        prompt = self._prompts.get(ticket.task, ticket.prompt_version)
        ref = AIRunRef(id=item.run_id, created_at=item.run_created_at)
        meta = RunContext(ticket.workflow, ticket.node)
        state = _Run(
            ctx, ticket.task, task, prompt, ref, item.trace_id, meta, calls=item.calls_before
        )
        state.redactions = dict(item.redactions)
        latency_ms = min(
            int((clock.now() - ticket.submitted_at).total_seconds() * 1000), MAX_LATENCY_MS
        )
        output: T | None = None
        usage = LLMUsage()
        request_id: str | None = None
        error: str | None = None
        raw: str | None = None
        reason: str | None = None
        retry: float | None = None
        if outcome.outcome is BatchItemOutcome.SUCCEEDED and outcome.response is not None:
            response = outcome.response
            usage, request_id, raw = response.usage, response.request_id, response.raw_text
            output = response.parsed
            if output is not None:
                run_status, call_status = AIRunStatus.SUCCEEDED, LLMCallStatus.OK
            else:
                run_status, call_status = AIRunStatus.NEEDS_REVIEW, LLMCallStatus.INVALID_OUTPUT
                reason, error = Reason.NO_VALID_OUTPUT, response.validation_error
        elif outcome.outcome in (BatchItemOutcome.EXPIRED, BatchItemOutcome.CANCELED):
            expired = outcome.outcome is BatchItemOutcome.EXPIRED
            run_status, call_status = AIRunStatus.DEFERRED, LLMCallStatus.UNAVAILABLE
            reason = Reason.BATCH_EXPIRED if expired else Reason.BATCH_CANCELED
            retry, error = DEFAULT_RETRY_AFTER_S, outcome.outcome.value
        else:
            exc = outcome.error
            if exc is not None:
                usage, request_id, error = exc.usage, exc.request_id, exc.message
            if lost_results:
                run_status, call_status = AIRunStatus.DEFERRED, LLMCallStatus.REJECTED
                reason, retry = Reason.BATCH_RESULTS_UNAVAILABLE, DEFAULT_RETRY_AFTER_S
            elif isinstance(exc, ProviderRefusalError):
                run_status, call_status = AIRunStatus.NEEDS_REVIEW, LLMCallStatus.REFUSED
                reason = Reason.NO_VALID_OUTPUT
            elif isinstance(exc, ProviderRejectedError):
                run_status, call_status = AIRunStatus.NEEDS_REVIEW, LLMCallStatus.REJECTED
                reason = Reason.NO_VALID_OUTPUT
            else:
                run_status, call_status = AIRunStatus.DEFERRED, LLMCallStatus.UNAVAILABLE
                reason, retry = Reason.PROVIDERS_UNAVAILABLE, DEFAULT_RETRY_AFTER_S
        cost = call_cost(spec, usage, batch=True)
        provider_ref = f"{ticket.batch_id}/{request_id or item.custom_id}"[:200]
        await self._record_call(
            state,
            spec,
            ticket.model,
            ticket.purpose,
            call_status,
            usage,
            latency_ms,
            request_id=provider_ref,
            error=error,
            output=raw,
            cost=cost,
            finish=AIRunFinish(
                status=run_status,
                finished_at=clock.now(),
                reason=reason,
                model=ticket.model,
                provider=ticket.provider,
                output=output.model_dump(mode="json") if output is not None else None,
                attempts=item.calls_before + 1,
                input_tokens=usage.input_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=cost,
                latency_ms=latency_ms,
            ),
        )
        return RouterResult(
            status=run_status,
            output=output,
            run=ref,
            trace_id=item.trace_id,
            task=ticket.task,
            prompt_version=ticket.prompt_version,
            model=ticket.model,
            provider=ticket.provider,
            usage=usage,
            cost_usd=cost,
            latency_ms=latency_ms,
            attempts=tuple(state.attempts),
            reason=reason,
            retry_after_s=retry,
            redactions=dict(item.redactions),
        )

    # ------------------------------------------------------------------ transcribe

    async def transcribe(
        self,
        ctx: TenantContext,
        task_name: str,
        *,
        audio: AudioInput,
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None = None,
        feature: AIFeature | None = None,
    ) -> RouterResult[Transcript]:
        """Speech to text for a `transcribe` task, through the speech adapters in candidate order.

        Refuses with `AIFeatureDisabledError` before any row or call when the feature is off.
        The run records the audio's hash (never the audio), its billed duration and cost; the
        transcript comes back on the result (`ai_runs.output` keeps only its metadata).
        """
        task = self._config.task(task_name)
        if task.mode != "transcribe":
            raise ValueError(f"task {task_name} is not a transcribe task")
        self._check_output_type(task_name, task, Transcript)
        await self.require_feature(ctx, task_name, feature)
        prompt = self._prompt(task_name, task)
        system = prompt.render(prompt_vars)
        refs = {
            **meta.input_refs,
            "mode": RunMode.TRANSCRIBE.value,
            "audio_sha256": hashlib.sha256(audio.data).hexdigest(),
        }
        state = await self._start(
            ctx,
            task_name,
            task,
            prompt,
            RunContext(meta.workflow, meta.node, refs, meta.shipment_id),
        )
        try:
            result = await self._transcribe(state, system, audio)
        except BaseException:
            await self._finish(state, AIRunStatus.FAILED, error="router error")
            raise
        transcript = result.output
        await self._finish(
            state,
            result.status,
            reason=result.reason,
            model=result.model,
            provider=result.provider,
            output=(
                {
                    "language": transcript.language,
                    "duration_s": str(transcript.duration_s),
                    "segments": len(transcript.segments),
                    "characters": len(transcript.text),
                }
                if transcript is not None
                else None
            ),
        )
        return result

    async def _transcribe(
        self, state: _Run, system: str, audio: AudioInput
    ) -> RouterResult[Transcript]:
        gate = await self._gate(state)
        if gate is not None:
            return self._result(state, AIRunStatus.DEFERRED, None, reason=gate[0], retry=gate[1])
        candidates = self._config.candidates(state.task_name)
        blocked: dict[str, int] = {}
        for index, model_id in enumerate(candidates):
            purpose = LLMCallPurpose.PRIMARY if index == 0 else LLMCallPurpose.FALLBACK
            spec = self._config.speech_models[model_id]
            check = self._admission(
                state, model_id, spec, purpose, configured=spec.provider in self._speech
            )
            if check is None:
                estimate = speech_cost(spec, audio.duration_s)
                if estimate > state.task.cost_ceiling_usd:
                    state.skip(model_id, spec.provider, purpose, Reason.OVER_COST_CEILING)
                    check = Reason.OVER_COST_CEILING
                else:
                    try:
                        affordable = await self._budget.can_spend(state.ctx.tenant_id, estimate)
                    except BudgetStoreUnavailableError:
                        affordable = False
                    if not affordable:
                        state.skip(model_id, spec.provider, purpose, Reason.BUDGET_EXHAUSTED)
                        return self._result(
                            state,
                            AIRunStatus.DEFERRED,
                            None,
                            reason=Reason.BUDGET_EXHAUSTED,
                            retry=DEFAULT_RETRY_AFTER_S,
                        )
            if check in PERMANENT_SKIPS:
                blocked[check] = blocked.get(check, 0) + 1
                continue
            if check is not None:
                continue
            request = TranscriptionRequest(
                task=state.task_name,
                model=model_id,
                audio=audio.data,
                media_type=audio.media_type,
                prompt=system,
                timeout_s=state.task.timeout_s,
                language_hints=audio.language_hints,
            )
            started = time.perf_counter()
            try:
                async with asyncio.timeout(state.task.timeout_s + TIMEOUT_GRACE_S):
                    response = await self._speech[spec.provider].transcribe(request)
            except Exception as exc:  # noqa: BLE001 - provider failures never reach callers
                await self._failed_call(state, spec, model_id, purpose, exc, _ms(started))
                continue
            self._health.record_success(spec.provider)
            state.answered = True
            await self._record_call(
                state,
                spec,
                model_id,
                purpose,
                LLMCallStatus.OK,
                LLMUsage(),
                response.latency_ms,
                request_id=response.request_id,
                cost=speech_cost(spec, response.duration_s),
            )
            return self._result(
                state,
                AIRunStatus.SUCCEEDED,
                _transcript(response),
                model=model_id,
                provider=spec.provider,
            )
        if sum(blocked.values()) == len(candidates):
            return self._result(
                state, AIRunStatus.NEEDS_REVIEW, None, reason=_blocked_reason(blocked)
            )
        if not state.rejected:
            return self._result(
                state,
                AIRunStatus.DEFERRED,
                None,
                reason=Reason.PROVIDERS_UNAVAILABLE,
                retry=self._retry_after(candidates),
            )
        return self._result(state, AIRunStatus.NEEDS_REVIEW, None, reason=Reason.NO_VALID_OUTPUT)

    # ------------------------------------------------------------------ shared steps

    def _prompt(self, task_name: str, task: TaskSpec) -> Prompt:
        prompt = self._prompts.get(task_name, task.prompt_version)
        if prompt.output_schema != task.output_schema:
            raise ValueError(
                f"prompt {task_name}/{task.prompt_version} declares {prompt.output_schema}, "
                f"tasks.yaml declares {task.output_schema}"
            )
        return prompt

    async def _start(
        self,
        ctx: TenantContext,
        task_name: str,
        task: TaskSpec,
        prompt: Prompt,
        meta: RunContext,
        *,
        tier: ModelTier | None = None,
        ceiling: Decimal | None = None,
        candidates: list[str] | None = None,
    ) -> _Run:
        run_id = new_id()
        trace_id = self._safe_trace_id(run_id)
        create = AIRunCreate(
            id=run_id,
            created_at=clock.now(),
            workflow=meta.workflow,
            node=meta.node,
            task=task_name,
            tier=tier or task.tier or SPEECH_TIER,
            prompt_id=prompt.id,
            prompt_version=prompt.version,
            prompt_hash=prompt.content_hash,
            input_refs=dict(meta.input_refs),
            trace_id=trace_id,
            shipment_id=meta.shipment_id,
        )
        ref = await self._recorder.start_run(ctx, create)
        return _Run(
            ctx,
            task_name,
            task,
            prompt,
            ref,
            trace_id,
            meta,
            ceiling=ceiling,
            candidate_ids=candidates,
        )

    def _prepare(self, state: _Run, messages: Sequence[LLMMessage]) -> tuple[LLMMessage, ...]:
        if state.task.allow_bank_details:
            return tuple(messages)
        prepared: list[LLMMessage] = []
        for message in messages:
            parts: list[ContentPart] = []
            for part in message.parts:
                if isinstance(part, TextPart):
                    parts.append(TextPart(self._redact_counted(state, part.text)))
                elif isinstance(part, ToolResultPart):
                    parts.append(replace(part, content=self._redact_counted(state, part.content)))
                else:
                    parts.append(part)
            prepared.append(replace(message, parts=tuple(parts)))
        return tuple(prepared)

    def _redact_counted(self, state: _Run, text: str) -> str:
        redacted = self._redact(text)
        for kind, n in redacted.counts.items():
            state.redactions[kind] = state.redactions.get(kind, 0) + n
        return redacted.text

    async def _gate(self, state: _Run) -> tuple[str, float] | None:
        try:
            if not await self._budget.acquire_rate(state.ctx.tenant_id):
                return Reason.RATE_LIMITED, DEFAULT_RETRY_AFTER_S
        except BudgetStoreUnavailableError:
            return Reason.BUDGET_STORE_UNAVAILABLE, DEFAULT_RETRY_AFTER_S
        return None

    async def _check_candidate(
        self,
        state: _Run,
        model_id: str,
        purpose: LLMCallPurpose,
        system: str,
        messages: Sequence[LLMMessage],
    ) -> str | None:
        """None when the model can be called now; otherwise why not."""
        spec = self._config.models[model_id]
        why = self._admission(
            state, model_id, spec, purpose, configured=spec.provider in self._providers
        )
        if why is not None:
            return why
        if not spec.supports_images and any(
            isinstance(p, ImagePart) for m in messages for p in m.parts
        ):
            state.skip(model_id, spec.provider, purpose, "no_image_support")
            return "no_image_support"
        estimate = self._estimate(state, spec, system, messages)
        ceiling = state.task.cost_ceiling_usd if state.ceiling is None else state.ceiling
        if estimate > ceiling:
            state.skip(model_id, spec.provider, purpose, Reason.OVER_COST_CEILING)
            return Reason.OVER_COST_CEILING
        if not await self._affordable(state, model_id, system, messages):
            state.skip(model_id, spec.provider, purpose, Reason.BUDGET_EXHAUSTED)
            return Reason.BUDGET_EXHAUSTED
        return None

    def _admission(
        self,
        state: _Run,
        model_id: str,
        spec: ModelSpec | SpeechModelSpec,
        purpose: LLMCallPurpose,
        *,
        configured: bool,
    ) -> str | None:
        """Policy first (the cell's regions, the excluded family), then availability."""
        why: str | None = None
        if self._regions and self._regions.isdisjoint(spec.allowed_regions):
            why = Reason.REGION_NOT_ALLOWED
        elif state.exclude_family is not None and spec.model_family == state.exclude_family:
            why = Reason.SAME_FAMILY
        elif not configured:
            why = "not_configured"
        elif not self._health.available(spec.provider):
            why = "circuit_open"
        if why is None:
            return None
        state.skip(model_id, spec.provider, purpose, why)
        if why in PERMANENT_SKIPS:
            log.info(
                "ai_candidate_skipped",
                task=state.task_name,
                model=model_id,
                reason=why,
                model_regions=list(spec.allowed_regions),
                cell_regions=sorted(self._regions),
            )
        return why

    def _estimate(
        self,
        state: _Run,
        spec: ModelSpec,
        system: str,
        messages: Sequence[LLMMessage],
        *,
        batch: bool = False,
    ) -> Decimal:
        chars = len(system) + sum(len(m.text) for m in messages)
        images = sum(1 for m in messages for p in m.parts if isinstance(p, ImagePart))
        return estimate_max_cost(
            spec, input_chars=chars, images=images, max_tokens=state.task.token_limit, batch=batch
        )

    async def _affordable(
        self, state: _Run, model_id: str, system: str, messages: Sequence[LLMMessage]
    ) -> bool:
        estimate = self._estimate(state, self._config.models[model_id], system, messages)
        try:
            return await self._budget.can_spend(state.ctx.tenant_id, estimate)
        except BudgetStoreUnavailableError:
            return False

    def _request(
        self,
        state: _Run,
        model_id: str,
        spec: ModelSpec,
        system: str,
        messages: tuple[LLMMessage, ...],
    ) -> LLMRequest:
        return LLMRequest(
            task=state.task_name,
            model=model_id,
            system=system,
            messages=messages,
            max_tokens=state.task.token_limit,
            timeout_s=state.task.timeout_s,
            temperature=state.task.temperature if spec.supports_temperature else None,
            effort=state.task.effort,
            schema_name=state.task.output_schema or "output",
        )

    async def _failed_call(
        self,
        state: _Run,
        spec: ModelSpec | SpeechModelSpec,
        model_id: str,
        purpose: LLMCallPurpose,
        exc: Exception,
        latency_ms: int,
        *,
        count_health: bool = True,
    ) -> None:
        """Record a call that raised. `count_health=False` when several runs share one provider
        call (a batch submission): its failure is counted against the provider once."""
        usage = LLMUsage()
        request_id = None
        if isinstance(exc, LLMProviderError):
            usage, request_id, detail = exc.usage, exc.request_id, exc.message
        else:
            detail = type(exc).__name__
        if isinstance(exc, ProviderRefusalError):
            status = LLMCallStatus.REFUSED
            state.answered = True
        elif isinstance(exc, ProviderRejectedError):
            status = LLMCallStatus.REJECTED
            state.rejected = True
        else:  # ProviderUnavailableError, timeouts, unexpected adapter errors
            status = LLMCallStatus.UNAVAILABLE
            if count_health:
                self._health.record_failure(spec.provider)
        if not isinstance(
            exc, ProviderUnavailableError | ProviderRejectedError | ProviderRefusalError
        ):
            log.warning("llm_call_error", task=state.task_name, model=model_id, error=detail)
        await self._record_call(
            state,
            spec,
            model_id,
            purpose,
            status,
            usage,
            latency_ms,
            request_id=request_id,
            error=detail,
        )

    async def _record_call(
        self,
        state: _Run,
        spec: ModelSpec | SpeechModelSpec,
        model_id: str,
        purpose: LLMCallPurpose,
        status: LLMCallStatus,
        usage: LLMUsage,
        latency_ms: int,
        *,
        request_id: str | None = None,
        error: str | None = None,
        output: str | None = None,
        cost: Decimal | None = None,
        finish: AIRunFinish | None = None,
    ) -> None:
        """One `llm_calls` row, spend and trace. `cost` overrides token pricing (batch prices,
        per-minute speech); speech calls carry no tokens."""
        if cost is None:
            cost = call_cost(spec, usage) if isinstance(spec, ModelSpec) else Decimal(0)
        state.calls += 1
        state.usage = state.usage + usage
        state.cost += cost
        state.attempts.append(Attempt(model_id, spec.provider, purpose, status, error))
        call = LLMCallCreate(
            ai_run_id=state.ref.id,
            created_at=clock.now(),
            task=state.task_name,
            attempt=state.calls,
            purpose=purpose,
            status=status,
            model=model_id,
            provider=spec.provider,
            prompt_id=state.prompt.id,
            prompt_version=state.prompt.version,
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=cost,
            latency_ms=latency_ms,
            provider_request_id=request_id,
            error=error,
            trace_id=state.trace_id,
        )
        # Commit the batch result and its usage together. Only the winner emits metrics.
        if finish is not None and not await self._recorder.finish_run_if_running(
            state.ctx, state.ref, finish, call
        ):
            return
        metrics.record_ai_cost(state.ctx.tenant_id, cost, task=state.task_name)
        try:
            await self._budget.record_spend(state.ctx.tenant_id, cost)
        except BudgetStoreUnavailableError:
            # llm_calls stays the source of truth for spend; the counter catches up next call.
            log.warning("ai_budget_record_failed", task=state.task_name)
        if finish is None:
            await self._recorder.record_call(state.ctx, call)
        self._trace(state, model_id, spec, purpose, status, usage, cost, latency_ms, error, output)

    def _trace(
        self,
        state: _Run,
        model_id: str,
        spec: ModelSpec | SpeechModelSpec,
        purpose: LLMCallPurpose,
        status: LLMCallStatus,
        usage: LLMUsage,
        cost: Decimal,
        latency_ms: int,
        error: str | None,
        output: str | None,
    ) -> None:
        metadata = {
            "tenant_id": str(state.ctx.tenant_id),
            "workflow": state.meta.workflow,
            "node": state.meta.node,
            "purpose": purpose.value,
        }
        if state.meta.shipment_id is not None:
            metadata["shipment_id"] = str(state.meta.shipment_id)
        try:
            self._tracer.record_generation(
                GenerationEvent(
                    trace_id=state.trace_id,
                    run_id=state.ref.id,
                    name=state.task_name,
                    model=model_id,
                    provider=spec.provider,
                    status=status.value,
                    usage=usage,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    prompt_id=state.prompt.id,
                    prompt_version=state.prompt.version,
                    metadata=metadata,
                    output=output,
                    error=error,
                )
            )
        except Exception as exc:  # noqa: BLE001 - tracing is best-effort
            log.warning("llm_trace_failed", error=type(exc).__name__)

    def _safe_trace_id(self, run_id: uuid.UUID) -> str:
        try:
            return self._tracer.trace_id_for(run_id)
        except Exception:  # noqa: BLE001 - tracing is best-effort
            return run_id.hex

    def _retry_after(self, candidates: Sequence[str]) -> float:
        providers = [
            (self._config.models.get(m) or self._config.speech_models[m]).provider
            for m in candidates
        ]
        waits = [self._health.retry_after_s(p) for p in providers]
        known = [w for w in waits if w is not None and w > 0]
        return min(known) if known else DEFAULT_RETRY_AFTER_S

    def _result[T: BaseModel](
        self,
        state: _Run,
        status: AIRunStatus,
        output: T | None,
        *,
        reason: str | None = None,
        retry: float | None = None,
        model: str | None = None,
        provider: str | None = None,
        agrees: bool | None = None,
    ) -> RouterResult[T]:
        return RouterResult(
            status=status,
            output=output,
            run=state.ref,
            trace_id=state.trace_id,
            task=state.task_name,
            prompt_version=state.prompt.version,
            model=model,
            provider=provider,
            usage=state.usage,
            cost_usd=state.cost,
            latency_ms=_ms(state.started),
            attempts=tuple(state.attempts),
            reason=reason,
            retry_after_s=retry,
            second_opinion_agrees=agrees,
            redactions=dict(state.redactions),
        )

    async def _finish(
        self,
        state: _Run,
        status: AIRunStatus,
        *,
        reason: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        output: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        await self._recorder.finish_run(
            state.ctx,
            state.ref,
            AIRunFinish(
                status=status,
                finished_at=clock.now(),
                reason=reason,
                model=model,
                provider=provider,
                output=output,
                attempts=state.calls,
                error=error,
                input_tokens=state.usage.input_tokens,
                cached_input_tokens=state.usage.cached_input_tokens,
                cache_write_tokens=state.usage.cache_write_tokens,
                output_tokens=state.usage.output_tokens,
                cost_usd=state.cost,
                latency_ms=_ms(state.started),
            ),
        )


class ChatStream:
    """Async-iterable chat answer; `result` is available once iteration finishes."""

    def __init__(
        self,
        router: ModelRouter,
        ctx: TenantContext,
        task_name: str,
        task: TaskSpec,
        messages: list[LLMMessage],
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None,
    ) -> None:
        self._router = router
        self.ctx = ctx
        self.task_name = task_name
        self.task = task
        self.messages = messages
        self.meta = meta
        self.prompt_vars = prompt_vars
        self.result: RouterResult[BaseModel] | None = None

    def __aiter__(self) -> AsyncIterator[str]:
        return self._router._chat(self)


@dataclass(frozen=True, slots=True)
class TurnResult:
    """How one planner step ended. `tool_calls` are requests only; nothing has run."""

    status: AIRunStatus
    run: AIRunRef
    model: str | None
    provider: str | None
    usage: LLMUsage
    cost_usd: Decimal
    tool_calls: tuple[ToolCallPart, ...]
    assistant: LLMMessage | None
    stop_reason: str | None
    reason: str | None
    retry_after_s: float | None
    redactions: Mapping[str, int] = field(default_factory=dict)


class PlannerStream:
    """Async-iterable planner step: text chunks; `result` is set once iteration finishes."""

    def __init__(
        self,
        router: ModelRouter,
        ctx: TenantContext,
        task_name: str,
        task: TaskSpec,
        messages: list[LLMMessage],
        tools: tuple[ToolSpec, ...],
        tools_enabled: bool,
        meta: RunContext,
        prompt_vars: Mapping[str, str] | None,
    ) -> None:
        self._router = router
        self.ctx = ctx
        self.task_name = task_name
        self.task = task
        self.messages = messages
        self.tools = tools
        self.tools_enabled = tools_enabled
        self.meta = meta
        self.prompt_vars = prompt_vars
        self.run: AIRunRef | None = None
        self.result: TurnResult | None = None

    def __aiter__(self) -> AsyncIterator[str]:
        return self._router._plan(self)


@dataclass(frozen=True, slots=True)
class BatchCollection[T: BaseModel]:
    """`collect_batch`'s answer. `done` False: still running (or the poll failed); collect again
    after `retry_after_s`, nothing was written. `done` True: `results` holds every item's result
    under the caller's key, and every run is finished."""

    done: bool
    results: Mapping[str, RouterResult[T]] = field(default_factory=dict)
    reason: str | None = None
    retry_after_s: float | None = None


def _transcript(response: TranscriptionResponse) -> Transcript:
    return Transcript(
        text=response.text,
        language=response.language,
        duration_s=response.duration_s,
        segments=[
            TranscriptSegment(start_ms=s.start_ms, end_ms=s.end_ms, text=s.text)
            for s in response.segments
        ],
    )


def outputs_agree(a: BaseModel, b: BaseModel) -> bool:
    """Two outputs agree when every decision field matches (confidence/evidence ignored)."""
    da = a.model_dump(mode="json", exclude=set(SECOND_OPINION_IGNORED_FIELDS))
    db = b.model_dump(mode="json", exclude=set(SECOND_OPINION_IGNORED_FIELDS))
    return bool(da == db)


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
