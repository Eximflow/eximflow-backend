from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import JsonValue

from app.core.constants import TaskQueueName
from app.core.ids import new_id
from app.core.tenancy import TenantContext


@dataclass
class EnqueuedTask:
    id: str
    task: str
    ctx: TenantContext
    payload: dict[str, JsonValue]
    queue: TaskQueueName


@dataclass
class FakeTaskQueue:
    # Not an init field (#130): a FastAPI dependency override `get_queue = FakeTaskQueue` builds
    # it with no arguments; as an init field FastAPI would pass the dataclass default sentinel.
    enqueued: list[EnqueuedTask] = field(default_factory=list, init=False)

    async def enqueue(
        self,
        task: str,
        ctx: TenantContext,
        payload: dict[str, JsonValue],
        *,
        queue: TaskQueueName = TaskQueueName.DEFAULT,
    ) -> str:
        task_id = str(new_id())
        self.enqueued.append(EnqueuedTask(task_id, task, ctx, payload, queue))
        return task_id
