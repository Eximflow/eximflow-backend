"""Records router runs and provider calls (`ai_runs`, `llm_calls`); reads them back as schemas.

Each write is its own short tenant transaction, so the record of a call survives whatever happens
to the caller's transaction (a failed workflow still shows what it spent). Implements the router's
`AIRunRecorder` protocol, and the router's
`FeatureGate` (the workspace's AI switches, ADR 0080).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date

from app.core import clock
from app.core.ai_features import AIFeature, FeatureDecision, decide
from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.core.tenancy import TenantContext
from app.repositories.ai_run import AIRunRepositories
from app.schemas.ai_run import (
    AIRunCreate,
    AIRunFinish,
    AIRunRead,
    AIRunRef,
    LLMCallCreate,
    LLMCallRead,
)
from app.services.ai_feature_service import credit_pause

type RepositoryScope = Callable[[TenantContext], AbstractAsyncContextManager[AIRunRepositories]]


class AIRunService:
    def __init__(self, scope: RepositoryScope) -> None:
        self._scope = scope

    async def start_run(self, ctx: TenantContext, run: AIRunCreate) -> AIRunRef:
        async with self._scope(ctx) as repos:
            await repos.runs.create(run, ctx.tenant_id)
        return run.ref

    async def record_call(self, ctx: TenantContext, call: LLMCallCreate) -> None:
        async with self._scope(ctx) as repos:
            await repos.calls.create(call, ctx.tenant_id)

    async def finish_run(self, ctx: TenantContext, ref: AIRunRef, finish: AIRunFinish) -> None:
        async with self._scope(ctx) as repos:
            if not await repos.runs.finish(ref, finish):
                raise NotFoundError("AI run not found", context={"run_id": str(ref.id)})

    async def finish_run_if_running(
        self,
        ctx: TenantContext,
        ref: AIRunRef,
        finish: AIRunFinish,
        call: LLMCallCreate | None = None,
    ) -> bool:
        async with self._scope(ctx) as repos:
            if not await repos.runs.finish(ref, finish, only_running=True):
                return False
            if call is not None:
                if call.ai_run_id != ref.id:
                    raise ValueError("Call belongs to a different run")
                await repos.calls.create(call, ctx.tenant_id)
            return True

    async def feature_decision(self, ctx: TenantContext, feature: AIFeature) -> FeatureDecision:
        """The router's backstop (ADR 0080): is this AI feature on for the workspace? No query
        when the deployment has it off."""
        switches = get_settings().ai_switches
        if not switches.allows(feature):
            return decide(feature, switches, {})
        paused: frozenset[str] = frozenset()
        async with self._scope(ctx) as repos:
            if repos.features is None:
                return decide(feature, switches, {})
            stored, modes = await repos.features.state()
            # A used-up `pause` allowance refuses with `allowance_exhausted` (ADR 0214).
            paused = await repos.features.paused_features(clock.now())
            # AI credits at 0 in `pause` mode, or the runaway cap (#709).
            credits = await credit_pause(repos.features)
            # EximFlow's override from `/ops/v1` (#716, ADR 0706).
            platform_off = await repos.features.platform_off()
        return decide(
            feature,
            switches,
            stored,
            modes=modes,
            paused=paused,
            credits_exhausted=credits.exhausted,
            credits_cap_reached=credits.cap_reached,
            platform_off=platform_off,
        )

    async def get_run(self, ctx: TenantContext, run_id: uuid.UUID) -> AIRunRead:
        async with self._scope(ctx) as repos:
            run = await repos.runs.get_by_id(run_id)
            if run is None:
                raise NotFoundError("AI run not found", context={"run_id": str(run_id)})
            return AIRunRead.model_validate(run)

    async def list_calls(self, ctx: TenantContext, run_id: uuid.UUID) -> Sequence[LLMCallRead]:
        async with self._scope(ctx) as repos:
            return [LLMCallRead.model_validate(c) for c in await repos.calls.list_for_run(run_id)]

    async def ensure_partitions(self, ctx: TenantContext, start: date, months: int = 3) -> int:
        async with self._scope(ctx) as repos:
            return await repos.runs.ensure_partitions(start, months)
