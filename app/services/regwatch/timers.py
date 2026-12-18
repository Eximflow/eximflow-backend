"""Regulatory watch timers (#169): `regwatch.check` (a source is due) and `regwatch.collect` (a
batch step to poll). Handlers only enqueue the worker task (`app.workers.regwatch`): fetching and
model batches run outside the timer's transaction. Both are platform-workspace timers; one found
in any other workspace is ignored. Redelivery enqueues the same idempotent task again."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.clients.queue.base import TaskQueue
from app.clients.queue.factory import get_task_queue
from app.core.constants import TaskQueueName
from app.core.logging import get_logger
from app.core.platform_ops_constants import PLATFORM_TENANT_ID
from app.core.tenancy import TenantContext
from app.services.regwatch import CHECK_TASK, CHECK_TIMER, COLLECT_TASK, COLLECT_TIMER

if TYPE_CHECKING:
    from app.repositories.unit_of_work import UnitOfWork
    from app.services.timer_handlers import TimerHandlerRegistry, TimerJob

log = get_logger("regwatch")


def _queue() -> TaskQueue:
    return get_task_queue()


async def handle_check(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    if ctx.tenant_id != PLATFORM_TENANT_ID:
        log.warning("regwatch_timer_outside_platform", kind=job.kind)
        return
    await _queue().enqueue(CHECK_TASK, ctx, {"source_id": str(job.subject_id)})


async def handle_collect(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    if ctx.tenant_id != PLATFORM_TENANT_ID:
        log.warning("regwatch_timer_outside_platform", kind=job.kind)
        return
    if job.payload.get("awaiting_ticket"):
        # Let timer dispatch back off and park this job for operator reconciliation.
        raise RuntimeError(
            "Regulatory submission has no confirmed ticket. Reconcile provider history before retrying."
        )
    await _queue().enqueue(
        COLLECT_TASK,
        ctx,
        {"snapshot_id": str(job.subject_id), "payload": dict(job.payload)},
        queue=TaskQueueName.AI_HEAVY,
    )


def register_regwatch_timers(registry: TimerHandlerRegistry) -> None:
    registry.register(CHECK_TIMER, handle_check)
    registry.register(COLLECT_TIMER, handle_collect)
