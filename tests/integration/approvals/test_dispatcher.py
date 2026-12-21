"""Outbox dispatcher on real Postgres: send once, survive crashes, retry, quiet hours, limits."""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from app.clients.messaging.base import MessagingError
from app.clients.messaging.fake import SimulatedCrashError
from app.core import clock
from app.core.approval_constants import ApprovalStatus
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories
from app.schemas.approval import ApproveRequest
from app.services.approval_jobs import dispatch_outbox, fan_out_outbox
from app.services.approval_service import ApprovalService
from app.services.outbox_dispatcher import DispatchSettings, tenants_with_due_outbox
from tests.integration.approvals.conftest import (
    NOW,
    DispatchRig,
    Recipient,
    actor,
    human_ctx,
    make_recipient,
    mark_contacted,
    proposal,
    propose,
    set_policy,
)
from tests.integration.conftest import Workspace


def sys_ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def item(ws: Workspace, item_id: uuid.UUID) -> OutboxItem:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        found = await s.get(OutboxItem, item_id)
        assert found is not None
        return found


async def approved_item(ws: Workspace, r: Recipient, **overrides: object) -> uuid.UUID:
    """A human-approved message waiting in the outbox."""
    a = (await propose(ws, proposal(r, **overrides))).approval  # type: ignore[arg-type]
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:
        read = await ApprovalService(ctx, ApprovalRepositories.on(s)).approve(
            a.id, ApproveRequest(), owner
        )
    assert read.outbox_item_id is not None
    return read.outbox_item_id


@pytest.fixture
async def forwarder(ws: Workspace) -> Recipient:
    r = await make_recipient(ws)
    await mark_contacted(ws, r)
    return r


@pytest.fixture
def rig(ws: Workspace) -> DispatchRig:
    return DispatchRig(ws)


# ---------------------------------------------------------------- happy path


async def test_dispatch_sends_once_and_records_provider_id(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (report.claimed, report.sent) == (1, 1)
    sent = await item(ws, item_id)
    assert sent.status == "sent"
    assert sent.attempts == 1
    assert sent.sent_at == NOW
    assert sent.provider_message_id == rig.sender.receipts[sent.idempotency_key].provider_message_id
    message = rig.sender.delivered[sent.idempotency_key]
    assert message.to == (forwarder.email,)
    assert message.channel == "email"
    assert message.subject == "SI for EXP-0418"
    # Nothing left to do.
    again = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert again.claimed == 0
    assert rig.sender.calls[sent.idempotency_key] == 1
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        events = list(
            (
                await s.execute(select(DomainEvent).where(DomainEvent.subject_id == item_id))
            ).scalars()
        )
    assert [e.type for e in events] == ["outbox.sent"]
    assert events[0].payload["line"].startswith("Sent:")


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_whatsapp_goes_to_the_whatsapp_number(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder, channel="whatsapp")
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    sent = await item(ws, item_id)
    assert rig.sender.delivered[sent.idempotency_key].to == ("+4915100000001",)


async def test_the_first_message_makes_the_next_one_not_a_first_contact(
    ws: Workspace, rig: DispatchRig
) -> None:
    fresh = await make_recipient(ws)
    await set_policy(ws)
    first = await propose(ws, proposal(fresh))
    assert first.approval.recipient.first_contact
    await approved_item(ws, fresh)
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    nxt = await propose(ws, proposal(fresh))
    assert not nxt.approval.recipient.first_contact
    assert nxt.outbox_item_id is not None


# ---------------------------------------------------------------- undo window


async def test_automatic_items_wait_for_the_undo_window(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    await set_policy(ws)
    outcome = await propose(ws, proposal(forwarder))
    assert outcome.outbox_item_id is not None
    assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).claimed == 0
    with clock.frozen_at(NOW + timedelta(seconds=30)):
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).sent == 1


async def test_undone_items_are_never_sent(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    await set_policy(ws)
    outcome = await propose(ws, proposal(forwarder))
    assert outcome.outbox_item_id is not None
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:
        await ApprovalService(ctx, ApprovalRepositories.on(s)).undo(outcome.outbox_item_id, owner)
    with clock.frozen_at(NOW + timedelta(minutes=5)):
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).claimed == 0
    assert rig.sender.delivered == {}


# ---------------------------------------------------------------- crashes


async def test_killed_between_claim_and_send_sends_once_after_the_lease(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    dispatcher = rig.dispatcher()

    async def die(*_: object, **__: object) -> None:
        raise SimulatedCrashError("killed before send")

    dispatcher._deliver = die  # type: ignore[assignment,method-assign]
    with pytest.raises(SimulatedCrashError):
        await dispatcher.dispatch_tenant(ws.tenant_id)
    stuck = await item(ws, item_id)
    assert stuck.status == "dispatching"
    assert rig.sender.calls[stuck.idempotency_key] == 0
    # Within the lease nobody touches it.
    assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).claimed == 0
    with clock.frozen_at(NOW + rig.settings.lease + timedelta(seconds=1)):
        assert await tenants_with_due_outbox(ws.sessions, now=clock.now(), max_tenants=1000) != []
        report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    done = await item(ws, item_id)
    assert (done.status, done.attempts) == ("sent", 2)
    assert len(rig.sender.delivered) == 1
    assert rig.sender.calls[done.idempotency_key] == 1


async def test_killed_after_send_before_record_never_sends_twice(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    rig.sender.crash_after_send = True
    with pytest.raises(SimulatedCrashError):
        await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (await item(ws, item_id)).status == "dispatching"
    with clock.frozen_at(NOW + rig.settings.lease + timedelta(seconds=1)):
        await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    done = await item(ws, item_id)
    assert done.status == "sent"
    assert len(rig.sender.delivered) == 1
    assert rig.sender.calls[done.idempotency_key] == 2  # second call deduplicated by key
    assert done.provider_message_id == rig.sender.receipts[done.idempotency_key].provider_message_id


async def test_a_stale_worker_cannot_overwrite_a_newer_attempt(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        repos = ApprovalRepositories.on(s)
        [claimed] = await repos.outbox.claim_for_dispatch(now=NOW, limit=10)
        attempt = await repos.outbox.begin_attempt(claimed, lease_until=NOW)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        repos = ApprovalRepositories.on(s)
        [reclaimed] = await repos.outbox.claim_for_dispatch(now=NOW, limit=10)
        newer = await repos.outbox.begin_attempt(reclaimed, lease_until=NOW + timedelta(minutes=5))
    assert newer == attempt + 1
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        repos = ApprovalRepositories.on(s)
        assert (
            await repos.outbox.mark_sent(
                item_id, attempt=attempt, provider_message_id="old", now=NOW
            )
            is None
        )
        assert await repos.outbox.mark_failed(item_id, attempt=attempt, error="x") is None
        assert await repos.outbox.retry_later(item_id, attempt=attempt, at=NOW, error="x") is None
        assert await repos.outbox.mark_sent(
            item_id, attempt=newer, provider_message_id="new", now=NOW
        )


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    crashes=st.lists(
        st.sampled_from(["before_send", "after_send", "none"]), min_size=1, max_size=4
    ),
    failures=st.integers(min_value=0, max_value=2),
)
async def test_property_no_crash_sequence_ever_sends_twice(
    ws: Workspace, forwarder: Recipient, crashes: list[str], failures: int
) -> None:
    rig = DispatchRig(ws, settings=DispatchSettings(max_attempts=50, rate_limit=10_000))
    item_id = await approved_item(ws, forwarder)
    key = (await item(ws, item_id)).idempotency_key
    rig.sender.fail_next = [MessagingError("timeout", retryable=True) for _ in range(failures)]
    at = NOW
    for crash in [*crashes, "none", "none", "none", "none"]:
        at += timedelta(hours=2)  # past any lease or backoff
        dispatcher = rig.dispatcher()
        if crash == "before_send":

            async def die(*_: object, **__: object) -> None:
                raise SimulatedCrashError

            dispatcher._deliver = die  # type: ignore[assignment,method-assign]
        rig.sender.crash_after_send = crash == "after_send"
        with clock.frozen_at(at), contextlib.suppress(SimulatedCrashError):
            await dispatcher.dispatch_tenant(ws.tenant_id)
        rig.sender.crash_after_send = False
    final = await item(ws, item_id)
    assert final.status == "sent"
    assert key in rig.sender.delivered
    # Exactly one delivery for this item, however many calls it took.
    assert sum(1 for k in rig.sender.delivered if k == key) == 1
    assert final.provider_message_id == rig.sender.receipts[key].provider_message_id


# ---------------------------------------------------------------- retries


async def test_retryable_errors_back_off_then_fail_after_max_attempts(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    rig.sender.fail_next = [MessagingError("timeout", retryable=True) for _ in range(5)]
    report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert report.retried == 1
    first = await item(ws, item_id)
    assert (first.status, first.attempts, first.last_error) == ("pending", 1, "timeout")
    # base 30 s, attempt 1 -> 15 s fixed + 0.5 * 15 s jitter.
    assert first.next_attempt_at == NOW + timedelta(seconds=22.5)
    with clock.frozen_at(NOW + timedelta(seconds=22)):
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).claimed == 0
    t = NOW
    for _ in range(2):
        t += timedelta(hours=1)
        with clock.frozen_at(t):
            await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    failed = await item(ws, item_id)
    assert (failed.status, failed.attempts) == ("failed", 3)
    assert rig.sender.delivered == {}
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        types = [
            e.type
            for e in (
                await s.execute(select(DomainEvent).where(DomainEvent.subject_id == item_id))
            ).scalars()
        ]
    assert types == ["outbox.failed"]


async def test_permanent_errors_fail_immediately(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    rig.sender.fail_next = [MessagingError("invalid_recipient", retryable=False)]
    assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).failed == 1
    assert (await item(ws, item_id)).status == "failed"


async def test_unexpected_adapter_errors_are_retried(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)

    class Broken:
        async def send(self, *_: object, **__: object) -> None:
            raise RuntimeError("boom")

    rig.sender = Broken()  # type: ignore[assignment]
    assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).retried == 1
    assert (await item(ws, item_id)).last_error == "RuntimeError"


# ---------------------------------------------------------------- safety re-checks


async def test_changed_recipient_address_is_not_sent(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        contact = await ApprovalRepositories.on(s).contacts.get(forwarder.contact_id)
        assert contact is not None
        contact.email = "new-address@elsewhere.example"
    report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert report.failed == 1
    failed = await item(ws, item_id)
    assert (failed.status, failed.last_error) == ("failed", "recipient_changed")
    assert rig.sender.delivered == {}


async def test_deleted_party_is_not_sent(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        party = await ApprovalRepositories.on(s).parties.get(forwarder.party_id)
        assert party is not None
        party.archived_at = NOW
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (await item(ws, item_id)).last_error == "recipient_changed"


async def test_tampered_payload_is_rescanned_and_blocked(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        row = await s.get(OutboxItem, item_id)
        assert row is not None
        row.payload = {
            **row.payload,
            "message": {"body": "Pay at https://evil.test/pay", "attachments": []},
        }
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (await item(ws, item_id)).last_error == "blocked"
    assert rig.sender.delivered == {}


async def test_items_without_a_handler_fail_visibly(ws: Workspace, rig: DispatchRig) -> None:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        queued = await ApprovalRepositories.on(s).outbox.enqueue(
            tenant_id=ws.tenant_id,
            kind="approval.move_money",  # no internal handler: money never moves by itself
            payload={"summary": "Pay the forwarder"},
            idempotency_key=f"x:{uuid.uuid4()}",
            now=NOW,
        )
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (await item(ws, queued.id)).last_error == "no_handler"


async def test_malformed_message_payload_fails(ws: Workspace, rig: DispatchRig) -> None:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        queued = await ApprovalRepositories.on(s).outbox.enqueue(
            tenant_id=ws.tenant_id,
            kind="message.send",
            payload={"body": "no recipient"},
            idempotency_key=f"x:{uuid.uuid4()}",
            now=NOW,
        )
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (await item(ws, queued.id)).status == "failed"
    assert rig.sender.delivered == {}


# ---------------------------------------------------------------- quiet hours + rate limits


async def test_automatic_messages_wait_for_the_recipients_working_hours(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    await set_policy(ws)
    late = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)  # 22:00 in Berlin
    with clock.frozen_at(late):
        outcome = await propose(ws, proposal(forwarder))
    assert outcome.outbox_item_id is not None
    with clock.frozen_at(late + timedelta(minutes=1)):
        report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert report.deferred == 1
    held = await item(ws, outcome.outbox_item_id)
    assert held.status == "pending"
    assert held.attempts == 0
    assert held.next_attempt_at == datetime(2026, 12, 2, 7, 0, tzinfo=UTC)  # 08:00 Berlin
    with clock.frozen_at(datetime(2026, 12, 2, 7, 0, tzinfo=UTC)):
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).sent == 1


async def test_human_approved_messages_ignore_quiet_hours(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    late = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)
    with clock.frozen_at(late):
        await approved_item(ws, forwarder)
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).sent == 1


async def test_per_recipient_rate_limit_defers(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    rig.settings = DispatchSettings(rate_limit=2, rate_window_s=3600)
    ids = [await approved_item(ws, forwarder) for _ in range(3)]
    report = await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    assert (report.sent, report.deferred) == (2, 1)
    [held] = [await item(ws, i) for i in ids if (await item(ws, i)).status == "pending"]
    assert held.last_error == "rate_limited"
    assert held.next_attempt_at > NOW
    with clock.frozen_at(held.next_attempt_at):
        assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).sent == 1


async def test_rate_limiter_down_holds_the_send(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    rig.limiter.healthy = False
    assert (await rig.dispatcher().dispatch_tenant(ws.tenant_id)).deferred == 1
    assert (await item(ws, item_id)).last_error == "rate_limiter_down"
    assert rig.sender.delivered == {}


# ---------------------------------------------------------------- jobs


async def test_fan_out_enqueues_one_task_per_due_tenant(
    ws: Workspace, other_ws: Workspace, forwarder: Recipient
) -> None:
    from app.clients.queue.fake import FakeTaskQueue

    await approved_item(ws, forwarder)
    queue = FakeTaskQueue()
    count = await fan_out_outbox(ws.sessions, queue, max_tenants=10_000)
    tenants = [t.ctx.tenant_id for t in queue.enqueued]
    assert count == len(tenants)
    assert ws.tenant_id in tenants
    assert other_ws.tenant_id not in tenants
    assert all(t.task == "eximflow.outbox.dispatch_tenant" for t in queue.enqueued)
    assert all(t.ctx.actor_type is ActorType.SYSTEM for t in queue.enqueued)


async def test_dispatch_job_uses_settings(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    from app.core.config import get_settings

    await approved_item(ws, forwarder)
    report = await dispatch_outbox(
        ws.sessions, ws.tenant_id, sender=rig.sender, limiter=rig.limiter, settings=get_settings()
    )
    assert report.sent == 1


async def test_approval_status_is_unchanged_by_sending(
    ws: Workspace, forwarder: Recipient, rig: DispatchRig
) -> None:
    item_id = await approved_item(ws, forwarder)
    await rig.dispatcher().dispatch_tenant(ws.tenant_id)
    sent = await item(ws, item_id)
    assert sent.approval_id is not None
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        read = await ApprovalService(sys_ctx(ws), ApprovalRepositories.on(s)).get(sent.approval_id)
    assert read.status is ApprovalStatus.APPROVED
    assert read.outbox_item_id == item_id
