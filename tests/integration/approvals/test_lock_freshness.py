"""Row locks re-read the row (#1081): a session that already holds an approval must see a decision
another transaction committed while it waited for the lock, so a second concurrent decision is
refused instead of deciding again (duplicate outbox item and audit). Synthetic data."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, update

from app.core.approval_constants import ApprovalStatus
from app.core.exceptions import ConflictError
from app.db.session import tenant_session
from app.models.approval import Approval
from app.models.audit import AuditLog
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories
from app.schemas.approval import ApproveRequest
from app.services.approval_service import ApprovalService
from tests.integration.approvals.conftest import (
    actor,
    human_ctx,
    make_recipient,
    proposal,
    propose,
    settings,
)
from tests.integration.conftest import Workspace


async def _pending(ws: Workspace) -> uuid.UUID:
    return (await propose(ws, proposal(await make_recipient(ws)))).approval.id


async def test_get_locked_sees_a_decision_committed_after_the_session_read_the_approval(
    ws: Workspace,
) -> None:
    approval_id = await _pending(ws)
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as first:
        repos = ApprovalRepositories.on(first)
        held = await repos.approvals.get(approval_id)
        assert held is not None
        assert held.status == ApprovalStatus.PENDING.value
        # Another request decides it and commits.
        async with tenant_session(ctx, ws.sessions) as second:
            await ApprovalService(
                ctx, ApprovalRepositories.on(second), settings=settings()
            ).approve(approval_id, ApproveRequest(), owner)
        locked = await repos.approvals.get_locked(approval_id)
        assert locked is held  # same identity, refreshed in place
        assert locked.status == ApprovalStatus.APPROVED.value
        assert locked.decided_by == owner.user_id


async def test_a_second_decision_waiting_on_the_lock_is_refused_not_repeated(
    ws: Workspace,
) -> None:
    approval_id = await _pending(ws)
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    holding = asyncio.Event()
    release = asyncio.Event()

    async def first_decision() -> None:
        async with tenant_session(ctx, ws.sessions) as s:
            service = ApprovalService(ctx, ApprovalRepositories.on(s), settings=settings())
            await service.approve(approval_id, ApproveRequest(), owner)
            holding.set()
            await release.wait()  # commit only once the second decision is queued on the lock

    async def second_decision() -> None:
        async with tenant_session(ctx, ws.sessions) as s:
            repos = ApprovalRepositories.on(s)
            # A caller that read the approval before deciding (it was still pending then).
            seen = await repos.approvals.get(approval_id)
            assert seen is not None
            assert seen.status == ApprovalStatus.PENDING.value
            await holding.wait()
            service = ApprovalService(ctx, repos, settings=settings())
            await service.approve(approval_id, ApproveRequest(), owner)

    first = asyncio.create_task(first_decision())
    second = asyncio.create_task(second_decision())
    await holding.wait()
    await asyncio.sleep(0.3)  # let the second decision block on the row lock
    assert not second.done()
    release.set()
    await first
    with pytest.raises(ConflictError) as refused:
        await second
    assert refused.value.details == {"status": ApprovalStatus.APPROVED.value}

    async with tenant_session(ctx, ws.sessions) as s:
        items = await s.scalar(
            select(func.count())
            .select_from(OutboxItem)
            .where(OutboxItem.approval_id == approval_id)
        )
        approved = await s.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.subject_id == approval_id, AuditLog.action == "approve")
        )
    assert (items, approved) == (1, 1)


async def test_by_outbox_item_sees_a_change_committed_after_the_session_read_the_approval(
    ws: Workspace,
) -> None:
    approval_id = await _pending(ws)
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:
        await ApprovalService(ctx, ApprovalRepositories.on(s), settings=settings()).approve(
            approval_id, ApproveRequest(), owner
        )
    async with tenant_session(ctx, ws.sessions) as first:
        repos = ApprovalRepositories.on(first)
        held = await repos.approvals.get(approval_id)
        assert held is not None
        assert held.outbox_item_id is not None
        version = held.version
        async with tenant_session(ctx, ws.sessions) as second:
            await second.execute(
                update(Approval)
                .where(Approval.id == approval_id)
                .values(status=ApprovalStatus.CANCELLED.value, version=Approval.version + 1)
            )
        locked = await repos.approvals.by_outbox_item(held.outbox_item_id)
        assert locked is held
        assert (locked.status, locked.version) == (ApprovalStatus.CANCELLED.value, version + 1)
