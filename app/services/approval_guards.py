"""Approval guards: module-specific conditions checked when a person approves an action.

`ApprovalService.approve` runs the guard registered for the approval's action type, inside the
same transaction, before anything is written. A guard raises a `ConflictError` (409) to refuse,
with a message saying what must change first. Guards run on every approval of that action type,
whatever automation proposed it, so they must let through what isn't theirs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from app.core import copy
from app.core.approval_constants import ActionType
from app.core.exceptions import ConflictError
from app.core.tenancy import TenantContext
from app.models.approval import Approval
from app.repositories.approval import ApprovalRepositories
from app.services.compose.finalize import finalize_guard
from app.services.payee_checks import payee_guard

ApprovalGuard = Callable[[TenantContext, ApprovalRepositories, Approval], Awaitable[None]]


class ApprovalGuards:
    def __init__(self) -> None:
        self._guards: dict[ActionType, list[ApprovalGuard]] = {}

    def register(self, action: ActionType, guard: ApprovalGuard) -> None:
        self._guards.setdefault(action, []).append(guard)

    async def check(
        self, ctx: TenantContext, repos: ApprovalRepositories, approval: Approval
    ) -> None:
        for guard in self._guards.get(ActionType(approval.action_type), []):
            await guard(ctx, repos, approval)


async def message_block_reason(
    ctx: TenantContext, repos: ApprovalRepositories, approval: Approval
) -> str | None:
    key = approval.dedupe_key or ""
    if (
        approval.automation == "documentation_desk"
        and approval.subject_type == "shipment"
        and any(
            tag in key
            for tag in (":bl_draft_awaited:", ":bl_final_awaited:", ":bl_correction_pending:")
        )
    ):
        # Recompute deterministic proposals only. Never run a model or a desk turn here.
        from app.ai.desks.base import CaseRef
        from app.ai.desks.documentation.desk import DocumentationDesk
        from app.ai.desks.runtime import _Scope
        from app.core import clock
        from app.repositories.desk import DeskRepositories

        if approval.subject_id is None or approval.desk_case_id is None:
            return "transport_changed"
        desk = DocumentationDesk()
        case = CaseRef(
            id=approval.desk_case_id,
            tenant_id=ctx.tenant_id,
            desk=desk.key,
            subject_type="shipment",
            subject_id=approval.subject_id,
        )
        now = clock.now()
        scope = _Scope(ctx, DeskRepositories.on(repos.session))
        snapshot = await desk.snapshot(scope, case, now=now)
        items = desk.open_items(snapshot, now=now)
        candidates = desk.candidates(snapshot, items, now=now)
        if not any(key == f"desk:{case.id}:{c.id}" for c in candidates):
            return "transport_changed"
    return await repos.approvals.message_block_reason(approval)


async def thread_guard(ctx: TenantContext, repos: ApprovalRepositories, approval: Approval) -> None:
    reason = await message_block_reason(ctx, repos, approval)
    if reason:
        raise ConflictError(copy.OUTBOX_ERRORS[reason], details={"code": reason})


def default_guards() -> ApprovalGuards:
    guards = ApprovalGuards()
    guards.register(ActionType.SEND_MESSAGE, thread_guard)
    guards.register(ActionType.SEND_PAYMENT_REMINDER, thread_guard)
    guards.register(ActionType.SEND_DOCUMENT, thread_guard)
    guards.register(ActionType.SEND_REMINDER, thread_guard)
    guards.register(ActionType.REQUEST_AMENDMENT, thread_guard)
    # A generated document can't be finalized over a blocking discrepancy (ADR 0053).
    guards.register(ActionType.FINALIZE_DOCUMENT, finalize_guard)
    # Money goes only to a verified, not recently changed account of the payee (ADR 0079).
    guards.register(ActionType.MOVE_MONEY, payee_guard)
    return guards


guards = default_guards()
