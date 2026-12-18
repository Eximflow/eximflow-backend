"""Where the router writes `ai_runs` / `llm_calls`. `AIRunService` is the database implementation;
`InMemoryRecorder` serves tests and evals."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.core.ai_features import AIFeature, FeatureDecision
from app.core.tenancy import TenantContext
from app.schemas.ai_run import AIRunCreate, AIRunFinish, AIRunRef, LLMCallCreate


class AIRunRecorder(Protocol):
    async def start_run(self, ctx: TenantContext, run: AIRunCreate) -> AIRunRef: ...

    async def record_call(self, ctx: TenantContext, call: LLMCallCreate) -> None: ...

    async def finish_run(self, ctx: TenantContext, ref: AIRunRef, finish: AIRunFinish) -> None: ...

    async def finish_run_if_running(
        self,
        ctx: TenantContext,
        ref: AIRunRef,
        finish: AIRunFinish,
        call: LLMCallCreate | None = None,
    ) -> bool:
        """Finish the run only if it is still `running` (atomic). False when another worker
        already finished it: collecting a batch twice records its results once."""
        ...


@runtime_checkable
class FeatureGate(Protocol):
    """The workspace's AI switches as the router sees them (ADR 0080). `AIRunService` implements
    it; the router asks before every run and refuses a task whose feature is off."""

    async def feature_decision(self, ctx: TenantContext, feature: AIFeature) -> FeatureDecision: ...


class InMemoryRecorder:
    def __init__(self) -> None:
        self.runs: dict[AIRunRef, tuple[TenantContext, AIRunCreate]] = {}
        self.calls: list[tuple[TenantContext, LLMCallCreate]] = []
        self.finished: dict[AIRunRef, AIRunFinish] = {}

    async def start_run(self, ctx: TenantContext, run: AIRunCreate) -> AIRunRef:
        self.runs[run.ref] = (ctx, run)
        return run.ref

    async def record_call(self, ctx: TenantContext, call: LLMCallCreate) -> None:
        self.calls.append((ctx, call))

    async def finish_run(self, ctx: TenantContext, ref: AIRunRef, finish: AIRunFinish) -> None:
        if ref not in self.runs:
            raise KeyError(ref)
        self.finished[ref] = finish

    async def finish_run_if_running(
        self,
        ctx: TenantContext,
        ref: AIRunRef,
        finish: AIRunFinish,
        call: LLMCallCreate | None = None,
    ) -> bool:
        if ref not in self.runs:
            raise KeyError(ref)
        if ref in self.finished:
            return False
        if call is not None:
            await self.record_call(ctx, call)
        self.finished[ref] = finish
        return True
