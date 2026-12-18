"""The AI-off suite (plan §1 rule 1, §9 AG1.6 "AI off", hard rule 12): with `AI_ENABLED=false`
no job in `tasks.yaml` calls a provider.

`drive_every_task` calls each task through its own router entry point (structured `run`, chat
`stream_chat`, planner `plan_turn`, `submit_batch`, `transcribe`) with arguments that would
succeed with AI on, and records what happened: the error raised, how many provider and speech
calls were made, and how many `ai_runs` rows were started. The suite then asserts every task
was refused with `ai_feature_disabled` before any row or call.

A task mode this file doesn't know fails loudly (`UnhandledModeError`), so a new mode can't
slip past the suite.
"""

from __future__ import annotations

import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.ai.router.batch import AudioInput, BatchInput
from app.ai.router.config import RouterConfig, TaskMode, TaskSpec
from app.ai.router.recording import AIRunRecorder
from app.ai.router.router import ModelRouter, RunContext
from app.ai.schemas import resolve_output_schema
from app.clients.llm.base import LLMMessage
from app.clients.llm.fake import FakeLLMProvider
from app.clients.speech.fake import FakeSpeechToText
from app.core.ai_features import AIFeature
from app.core.exceptions import AIFeatureDisabledError
from app.core.tenancy import TenantContext
from app.schemas.ai_run import AIRunCreate, AIRunFinish, AIRunRef, LLMCallCreate

HANDLED_MODES: frozenset[str] = frozenset({"structured", "chat", "planner", "batch", "transcribe"})
META = RunContext(workflow="eval", node="ai_off")
# A shared task's switch is the caller's: any feature does; AI off turns them all off.
CALLER_FEATURE = AIFeature.SMART_INBOX


class UnhandledModeError(AssertionError):
    pass


class CountingRecorder:
    """An `AIRunRecorder` that only counts: with AI off it must never be called."""

    def __init__(self) -> None:
        self.started = 0
        self.calls = 0

    async def start_run(self, ctx: TenantContext, run: AIRunCreate) -> AIRunRef:
        self.started += 1
        return run.ref

    async def record_call(self, ctx: TenantContext, call: LLMCallCreate) -> None:
        self.calls += 1

    async def finish_run(self, ctx: TenantContext, ref: AIRunRef, finish: AIRunFinish) -> None:
        return None

    async def finish_run_if_running(
        self,
        ctx: TenantContext,
        ref: AIRunRef,
        finish: AIRunFinish,
        call: LLMCallCreate | None = None,
    ) -> bool:
        return True


@dataclass(frozen=True)
class TaskOutcome:
    task: str
    mode: str
    feature: str | None
    error: AIFeatureDisabledError | None
    provider_calls: int
    speech_calls: int
    runs_started: int

    @property
    def refused_cleanly(self) -> bool:
        return (
            self.error is not None
            and self.provider_calls == 0
            and self.speech_calls == 0
            and self.runs_started == 0
        )


def check_modes_handled() -> None:
    declared = set(typing.get_args(TaskMode.__value__))
    if declared != HANDLED_MODES:
        raise UnhandledModeError(f"task modes {sorted(declared ^ HANDLED_MODES)} not handled")


async def _call(
    router: ModelRouter, ctx: TenantContext, name: str, spec: TaskSpec
) -> AIFeatureDisabledError | None:
    feature = CALLER_FEATURE if spec.feature_from_caller else None
    family = (
        router.config.family_of(router.config.candidates(name)[0]) if spec.exclude_family else None
    )
    messages = [LLMMessage.user("Please quote 20 MT acetone CIF Hamburg.")]
    try:
        match spec.mode:
            case "structured":
                assert spec.output_schema is not None
                await router.run(
                    ctx,
                    name,
                    messages=messages,
                    output_type=resolve_output_schema(spec.output_schema),
                    meta=META,
                    feature=feature,
                    exclude_family=family,
                )
            case "chat":
                async for _ in router.stream_chat(ctx, name, messages=messages, meta=META):
                    pass
            case "planner":
                stream = router.plan_turn(
                    ctx, name, messages=messages, tools=(), tools_enabled=False, meta=META
                )
                async for _ in stream:
                    pass
            case "batch":
                assert spec.output_schema is not None
                await router.submit_batch(
                    ctx,
                    name,
                    items=[BatchInput(key="1", messages=messages)],
                    output_type=resolve_output_schema(spec.output_schema),
                    meta=META,
                    feature=feature,
                    exclude_family=family,
                )
            case "transcribe":
                await router.transcribe(
                    ctx,
                    name,
                    audio=AudioInput(
                        data=b"RIFF....WAVEfmt ", media_type="audio/wav", duration_s=Decimal("3")
                    ),
                    meta=META,
                    feature=feature,
                )
            case _:
                raise UnhandledModeError(f"task {name}: mode {spec.mode}")
    except AIFeatureDisabledError as exc:
        return exc
    return None


async def drive_every_task(
    router: ModelRouter,
    ctx: TenantContext,
    *,
    providers: Mapping[str, FakeLLMProvider],
    speech: Mapping[str, FakeSpeechToText],
    recorder: CountingRecorder,
    tasks: Sequence[str] | None = None,
) -> list[TaskOutcome]:
    """Call every task (or `tasks`) once; count what each call reached."""
    check_modes_handled()
    config: RouterConfig = router.config
    outcomes: list[TaskOutcome] = []
    for name in tasks or sorted(config.tasks):
        spec = config.task(name)
        before = (
            sum(len(p.calls) for p in providers.values()),
            sum(len(s.calls) for s in speech.values()),
            recorder.started,
        )
        error = await _call(router, ctx, name, spec)
        outcomes.append(
            TaskOutcome(
                task=name,
                mode=spec.mode,
                feature=spec.feature.value if spec.feature else None,
                error=error,
                provider_calls=sum(len(p.calls) for p in providers.values()) - before[0],
                speech_calls=sum(len(s.calls) for s in speech.values()) - before[1],
                runs_started=recorder.started - before[2],
            )
        )
    return outcomes


def recorder_protocol_check(recorder: CountingRecorder) -> AIRunRecorder:
    """`CountingRecorder` satisfies the router's recorder port (checked by mypy)."""
    return recorder
