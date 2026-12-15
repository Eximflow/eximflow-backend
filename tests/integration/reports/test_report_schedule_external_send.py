"""A report schedule run emailed to an outside address (#891, ADR 0393 "Outside recipients", ADR
0076 amendment 3): a `report_schedule.external_email` item goes out through the workspace's
connected mailbox with the run's `REPORT_EXPORT` document attached, only while the schedule is
live, active, approved and unchanged since approval and the address is still one of its outside
recipients. Items are inserted the way part 2 (the runner) will write them. All data is
synthetic."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from app.clients.composio.base import Tools
from app.clients.composio.fake import FakeComposioClient
from app.clients.mailer.fake import FakeSystemMailer
from app.clients.mailer.sender import NotificationEmailSender
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock, copy
from app.core.constants import Channel, Role
from app.core.record_constants import (
    NOTIFICATION_EMAIL_KIND,
    REPORT_EXPORT_DOCUMENT_TYPE,
    REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND,
)
from app.db.session import tenant_session
from app.models.report_schedule import ReportScheduleRun
from app.repositories.reliability import OutboxRepository
from app.services.outbox_dispatcher import DispatchSettings, OutboxDispatcher
from app.services.outbox_handlers import SentHookRegistry
from app.services.outbox_handlers import sent_hooks as registered_sent_hooks
from app.services.report_schedule_external_delivery import idempotency_key
from tests.integration.approvals.test_composio_delivery import dispatcher as composio_dispatcher
from tests.integration.approvals.test_composio_delivery import gmail_connection, stored_document
from tests.integration.conftest import Workspace
from tests.integration.records.conftest import ctx_for, rows
from tests.integration.reports.support import ok
from tests.integration.reports.test_report_schedule_run_emails import _email, _put
from tests.integration.reports.test_report_schedule_run_emails import _enqueue as _member_enqueue
from tests.integration.reports.test_report_schedules_api import (
    APPROVALS,
    URL,
    WEEKLY,
    etag,
    fingerprint,
    make,
    patch,
    user_id,
)

pytestmark = pytest.mark.asyncio

RM = "rm@bank.example"
CSV = b"order,buyer,balance\nSO-1,Acme,synthetic\n"
SUBJECT = "Weekly order book"
BODY = "Please find this week's order book attached."
Headers = dict[str, str]


# ---------------------------------------------------------------- builders


async def _approved(
    client: httpx.AsyncClient, ws: Workspace, outside: str = RM, **kw: Any
) -> dict[str, Any]:
    """An active schedule with the owner and one outside address, approved through the API."""
    h = ws.headers()
    made = await make(client, h, [{"user_id": str(ws.owner_id)}, {"email": outside}], **kw)
    assert made["status"] == "pending_approval"
    await ok(await client.post(f"{APPROVALS}/{made['approval_id']}/approve", json={}, headers=h))
    s = await ok(await client.get(f"{URL}/{made['id']}", headers=h))
    assert s["status"] == "active"
    return s


async def _document(ws: Workspace, storage: FakeStorage, *, archived: bool = False) -> uuid.UUID:
    return await stored_document(
        ws,
        storage,
        CSV + uuid.uuid4().hex.encode(),
        name="order-book-2026-12-07.csv",
        mime="text/csv",
        archived=archived,
        code=REPORT_EXPORT_DOCUMENT_TYPE,
    )


async def _run(ws: Workspace, schedule_id: str, document_id: uuid.UUID | None) -> uuid.UUID:
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        run = ReportScheduleRun(
            tenant_id=ws.tenant_id,
            schedule_id=uuid.UUID(schedule_id),
            ran_at=clock.now(),
            status="sent",
            recipient_count=2,
            trigger="manual",
            document_id=document_id,
        )
        s.add(run)
        await s.flush()
        return run.id


async def _payload(ws: Workspace, schedule: dict[str, Any], doc: uuid.UUID) -> dict[str, Any]:
    fp = await fingerprint(ws, schedule["id"])
    assert fp is not None
    return {
        "to": RM,
        "subject": SUBJECT,
        "body_text": BODY,
        "summary": f"{SUBJECT} to {RM}",
        "document_id": str(doc),
        "fingerprint": fp,
    }


async def _enqueue(
    ws: Workspace,
    *,
    run_id: uuid.UUID,
    approval_id: uuid.UUID | str | None,
    payload: dict[str, Any],
    key: str | None = None,
) -> uuid.UUID:
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        item = await OutboxRepository(s).enqueue(
            tenant_id=ws.tenant_id,
            kind=REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND,
            payload=payload,
            idempotency_key=key
            or idempotency_key(run_id, str(payload.get("to", ""))) + f":{uuid.uuid4().hex[:6]}",
            now=clock.now(),
            approval_id=uuid.UUID(str(approval_id)) if approval_id else None,
            subject_type="report_schedule_run",
            subject_id=run_id,
        )
        return item.id


async def _queued(
    ws: Workspace, storage: FakeStorage, schedule: dict[str, Any], **change: Any
) -> tuple[uuid.UUID, uuid.UUID]:
    """A run with its file and one valid item to RM (payload fields overridden by `change`);
    returns (item id, document id)."""
    doc = await _document(ws, storage)
    run_id = await _run(ws, schedule["id"], doc)
    payload = {**(await _payload(ws, schedule, doc)), **change}
    item = await _enqueue(ws, run_id=run_id, approval_id=schedule["approval_id"], payload=payload)
    return item, doc


def _dispatcher(
    ws: Workspace,
    sender: FakeMessagingSender,
    *,
    rate_limit: int = 100,
    hooks: SentHookRegistry | None = None,
    limiter: MemoryRateLimiter | None = None,
    mailer: FakeSystemMailer | None = None,
    storage: FakeStorage | None = None,
) -> OutboxDispatcher:
    actions = (
        {NOTIFICATION_EMAIL_KIND: NotificationEmailSender(mailer, storage=lambda: storage)}
        if mailer is not None and storage is not None
        else None
    )
    return OutboxDispatcher.on_sessions(
        ws.sessions,
        sender,
        limiter or MemoryRateLimiter(),
        settings=DispatchSettings(max_attempts=3, rate_limit=rate_limit),
        rand=lambda: 0.5,
        sent_hooks=hooks,
        actions=actions,
    )


async def _outcome(ws: Workspace, item_id: uuid.UUID) -> tuple[str, str | None]:
    [(status, error)] = await rows(
        ws, "SELECT status, last_error FROM outbox WHERE id = :i", i=item_id
    )
    return str(status), error


async def _refused(ws: Workspace, item_id: uuid.UUID, code: str) -> None:
    """Failed for good with `code`, an audit line naming it and one `outbox.failed` event."""
    assert await _outcome(ws, item_id) == ("failed", code)
    audit = await rows(
        ws, "SELECT changes->'error'->>'to' FROM audit_log WHERE subject_id = :i", i=item_id
    )
    assert (code,) in audit
    events = await rows(
        ws,
        "SELECT type, payload->>'reason' FROM domain_events WHERE subject_id = :i",
        i=item_id,
    )
    assert events == [("outbox.failed", copy.OUTBOX_ERRORS[code])]


# ---------------------------------------------------------------- AC1


async def test_ac1_approved_item_is_sent_with_the_file(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    schedule = await _approved(client, ws)
    doc = await _document(ws, storage)
    run_id = await _run(ws, schedule["id"], doc)
    payload = await _payload(ws, schedule, doc)
    key = idempotency_key(run_id, RM)
    item = await _enqueue(
        ws, run_id=run_id, approval_id=schedule["approval_id"], payload=payload, key=key
    )
    # Enqueued again with the same key: the same item.
    again = await _enqueue(
        ws, run_id=run_id, approval_id=schedule["approval_id"], payload=payload, key=key
    )
    assert again == item
    # No sent hook is registered for report schedules, and none runs.
    assert registered_sent_hooks.get("report_schedule") is None
    sender = FakeMessagingSender()
    report = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)

    assert report.outcomes[item] == "sent"
    message = sender.delivered[key]
    assert message.channel is Channel.EMAIL
    assert message.to == (RM,)
    assert (message.subject, message.body) == (SUBJECT, BODY)
    assert message.attachments == (doc,)
    assert message.tenant_id == ws.tenant_id
    [(status, provider_id, approval)] = await rows(
        ws, "SELECT status, provider_message_id, approval_id FROM outbox WHERE id = :i", i=item
    )
    assert (status, provider_id) == ("sent", sender.receipts[key].provider_message_id)
    assert str(approval) == schedule["approval_id"]
    events = await rows(
        ws,
        "SELECT type, payload->>'approval_id', payload->>'kind' FROM domain_events"
        " WHERE subject_id = :i",
        i=item,
    )
    assert events == [("outbox.sent", schedule["approval_id"], REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND)]
    [(action, summary)] = await rows(
        ws, "SELECT action, summary FROM audit_log WHERE subject_id = :i", i=item
    )
    assert action == "send"
    assert SUBJECT in summary
    assert (
        await rows(ws, "SELECT id FROM domain_events WHERE type = 'outbox.sent_hook_failed'") == []
    )
    # A second dispatch sends nothing.
    again_report = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)
    assert again_report.outcomes.get(item) is None
    assert sender.calls[key] == 1

    # Hooks registered for other subject types never run for this item's approval
    # (`report_schedule`; nothing registers a hook for it).
    calls: list[str] = []

    def recording(subject: str) -> Any:
        async def hook(*_: Any) -> None:
            calls.append(subject)

        return hook

    hooks = SentHookRegistry()
    for subject in ("report_schedule_run", "test_subject"):
        hooks.register(subject, recording(subject))
    other_item, _ = await _queued(ws, storage, schedule)
    report = await _dispatcher(ws, sender, hooks=hooks).dispatch_tenant(ws.tenant_id)
    assert report.outcomes[other_item] == "sent"
    assert calls == []

    # Through the real connected-mailbox path: the REPORT_EXPORT document is read under the
    # tenant and attached; it is the only attachment.
    await gmail_connection(ws)
    mailbox_item, _ = await _queued(ws, storage, schedule)
    composio = FakeComposioClient()
    report = await composio_dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)
    assert report.outcomes[mailbox_item] == "sent"
    [staged] = composio.staged
    assert staged.content.startswith(CSV)
    assert staged.file.name == "order-book-2026-12-07.csv"
    [call] = composio.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
    assert call.arguments["recipient_email"] == RM
    assert call.arguments["subject"] == SUBJECT
    assert call.arguments["attachment"] == [staged.file.as_argument()]

    # A workspace with no connected mailbox: failed with the adapter's `no_connection`.
    theirs = await _approved(client, other_ws)
    lone, _ = await _queued(other_ws, storage, theirs)
    composio = FakeComposioClient()
    report = await composio_dispatcher(other_ws, composio, storage=storage).dispatch_tenant(
        other_ws.tenant_id
    )
    assert report.outcomes[lone] == "failed"
    assert await _outcome(other_ws, lone) == ("failed", "no_connection")
    assert composio.executed == []


# ---------------------------------------------------------------- AC2


async def _pause(client: httpx.AsyncClient, ws: Workspace, s: dict[str, Any]) -> None:
    r = await client.post(
        f"{URL}/{s['id']}/pause", headers={**ws.headers(), "If-Match": etag(s["version"])}
    )
    await ok(r)


async def _archive(client: httpx.AsyncClient, ws: Workspace, s: dict[str, Any]) -> None:
    r = await client.delete(
        f"{URL}/{s['id']}", headers={**ws.headers(), "If-Match": etag(s["version"])}
    )
    assert r.status_code == 204, r.text


async def _edit(
    client: httpx.AsyncClient, ws: Workspace, s: dict[str, Any], change: dict[str, Any]
) -> dict[str, Any]:
    return await patch(client, ws.headers(), s, change)


CHANGES = {
    # Refused.
    "paused": "report_schedule_changed",
    "archived": "report_schedule_archived",
    "subject": "report_schedule_changed",
    "message": "report_schedule_changed",
    "format": "report_schedule_changed",
    "target": "report_schedule_changed",
    "outside_addresses": "report_schedule_changed",
    "other_approval": "report_schedule_changed",
    "stale_fingerprint": "report_schedule_changed",
    # Still sent: not part of what was approved.
    "cadence": "sent",
    "name": "sent",
    "member_recipients": "sent",
}


@pytest.mark.parametrize("change", list(CHANGES), ids=list(CHANGES))
async def test_ac2_schedule_changes_refuse_the_send(
    change: str, client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    schedule = await _approved(client, ws)
    override: dict[str, Any] = {}
    approval: str = schedule["approval_id"]
    if change == "stale_fingerprint":
        override["fingerprint"] = "0" * 64
    if change == "other_approval":
        # A real, approved approval, but another schedule's.
        approval = (await _approved(client, ws, name="Another book"))["approval_id"]
    doc = await _document(ws, storage)
    run_id = await _run(ws, schedule["id"], doc)
    payload = {**(await _payload(ws, schedule, doc)), **override}
    item = await _enqueue(ws, run_id=run_id, approval_id=approval, payload=payload)

    members = [{"user_id": str(ws.owner_id)}, {"email": RM}]
    if change == "paused":
        await _pause(client, ws, schedule)
    elif change == "archived":
        await _archive(client, ws, schedule)
    elif change == "subject":
        assert (await _edit(client, ws, schedule, {"subject": "Changed"}))[
            "status"
        ] == "pending_approval"
    elif change == "message":
        await _edit(client, ws, schedule, {"message": "Now with a note."})
    elif change == "format":
        await _edit(client, ws, schedule, {"format": "csv"})
    elif change == "target":
        await _edit(
            client,
            ws,
            schedule,
            {
                "target": {
                    "kind": "report",
                    "report_key": "shipment-register",
                    "saved_view_id": None,
                }
            },
        )
    elif change == "outside_addresses":
        await _edit(client, ws, schedule, {"recipients": [*members, {"email": "ops@bank.example"}]})
    elif change == "cadence":
        s = await _edit(client, ws, schedule, {"cadence": {**WEEKLY, "weekdays": [5]}})
        assert s["status"] == "active"
    elif change == "name":
        assert (await _edit(client, ws, schedule, {"name": "Renamed"}))["status"] == "active"
    elif change == "member_recipients":
        sales = await user_id(ws, await ws.add_member(Role.SALES))
        s = await _edit(client, ws, schedule, {"recipients": [*members, {"user_id": sales}]})
        assert (s["status"], s["approval_id"]) == ("active", schedule["approval_id"])

    sender = FakeMessagingSender()
    report = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)
    expected = CHANGES[change]
    if expected == "sent":
        assert report.outcomes[item] == "sent"
        [message] = sender.delivered.values()
        assert (message.to, message.attachments) == ((RM,), (doc,))
        return
    assert report.outcomes[item] == "failed"
    assert sender.delivered == {}
    await _refused(ws, item, expected)
    # Final, not retried.
    again = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)
    assert (again.claimed, sender.delivered) == (0, {})


# ---------------------------------------------------------------- AC3


async def test_ac3_address_file_and_content_checks(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    schedule = await _approved(client, ws)
    good = await _payload(ws, schedule, await _document(ws, storage))
    expected: dict[uuid.UUID, str] = {}
    approval = schedule["approval_id"]

    item, _ = await _queued(ws, storage, schedule, to="x@evil.example")
    expected[item] = "recipient_changed"

    mine, theirs = await _document(ws, storage), await _document(ws, storage)
    run_id = await _run(ws, schedule["id"], mine)
    item = await _enqueue(
        ws, run_id=run_id, approval_id=approval, payload={**good, "document_id": str(theirs)}
    )
    expected[item] = "attachment_not_allowed"
    bare = await _run(ws, schedule["id"], None)
    item = await _enqueue(
        ws, run_id=bare, approval_id=approval, payload={**good, "document_id": str(mine)}
    )
    expected[item] = "attachment_not_allowed"
    archived = await _document(ws, storage, archived=True)
    archived_run = await _run(ws, schedule["id"], archived)
    item = await _enqueue(
        ws,
        run_id=archived_run,
        approval_id=approval,
        payload={**good, "document_id": str(archived)},
    )
    expected[item] = "attachment_not_allowed"

    no_subject = {k: v for k, v in good.items() if k != "subject"}
    expected[await _enqueue(ws, run_id=run_id, approval_id=approval, payload=no_subject)] = (
        "report_email_malformed"
    )
    bad_doc = {**good, "document_id": "not-a-uuid"}
    expected[await _enqueue(ws, run_id=run_id, approval_id=approval, payload=bad_doc)] = (
        "report_email_malformed"
    )
    expected[await _enqueue(ws, run_id=run_id, approval_id=None, payload=good)] = (
        "report_email_malformed"
    )

    blocked, _ = await _queued(
        ws, storage, schedule, body_text=f"{BODY}\nPay at https://pay.evil.example/now"
    )
    expected[blocked] = "blocked"

    # The address in another case is the same outside recipient: sent, lower-cased.
    shouting, shouting_doc = await _queued(ws, storage, schedule, to="RM@Bank.example")

    sender = FakeMessagingSender()
    report = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)
    for item_id, code in expected.items():
        assert report.outcomes[item_id] == "failed", code
        await _refused(ws, item_id, code)
    assert report.outcomes[shouting] == "sent"
    [message] = sender.delivered.values()
    assert (message.to, message.attachments) == ((RM,), (shouting_doc,))

    # Removed since: the outside addresses changed and a person approved them again; an item for
    # the old address carrying the new approval and fingerprint is still refused.
    h = ws.headers()
    current = await ok(await client.get(f"{URL}/{schedule['id']}", headers=h))
    changed = await patch(
        client,
        h,
        current,
        {"recipients": [{"user_id": str(ws.owner_id)}, {"email": "ops@bank.example"}]},
    )
    await ok(await client.post(f"{APPROVALS}/{changed['approval_id']}/approve", json={}, headers=h))
    reapproved = await ok(await client.get(f"{URL}/{schedule['id']}", headers=h))
    assert reapproved["status"] == "active"
    removed, _ = await _queued(ws, storage, reapproved)
    report = await _dispatcher(ws, sender).dispatch_tenant(ws.tenant_id)
    assert report.outcomes[removed] == "failed"
    await _refused(ws, removed, "recipient_changed")
    assert len(sender.delivered) == 1


# ---------------------------------------------------------------- AC4


async def test_ac4_rate_limit_isolation_and_regressions(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    schedule = await _approved(client, ws)
    # Three items to one address with a limit of two: the third waits, as for messages.
    items = [(await _queued(ws, storage, schedule))[0] for _ in range(3)]
    sender = FakeMessagingSender()
    report = await _dispatcher(ws, sender, rate_limit=2).dispatch_tenant(ws.tenant_id)
    assert sorted(report.outcomes[i] for i in items) == ["deferred", "sent", "sent"]
    [held] = [i for i in items if report.outcomes[i] == "deferred"]
    assert await _outcome(ws, held) == ("pending", "rate_limited")
    assert len(sender.delivered) == 2

    # Tenant B names tenant A's run, approval, fingerprint and file: RLS hides the run, so the
    # schedule is "changed"; nothing is sent and A's own pending item is never claimed by B.
    doc = await _document(ws, storage)
    run_id = await _run(ws, schedule["id"], doc)
    payload = await _payload(ws, schedule, doc)
    a_item = await _enqueue(ws, run_id=run_id, approval_id=schedule["approval_id"], payload=payload)
    b_item = await _enqueue(
        other_ws, run_id=run_id, approval_id=schedule["approval_id"], payload=payload
    )
    b_sender = FakeMessagingSender()
    b_report = await _dispatcher(other_ws, b_sender).dispatch_tenant(other_ws.tenant_id)
    assert a_item not in b_report.outcomes
    assert b_report.outcomes[b_item] == "failed"
    assert b_sender.delivered == {}
    await _refused(other_ws, b_item, "report_schedule_changed")
    assert await rows(other_ws, "SELECT id FROM outbox WHERE id = :i", i=a_item) == []

    # Tenant A's dispatch sends A's item, alongside a member's email of the same run (#890):
    # the member path is untouched.
    owner_email = await _email(ws, str(ws.owner_id))
    key = f"report-schedules/{run_id}.csv"
    await _put(storage, ws, key)
    member_item = await _member_enqueue(
        ws, run_id=run_id, to=owner_email, user=str(ws.owner_id), keys=[key]
    )
    mailer = FakeSystemMailer()
    a_sender = FakeMessagingSender()
    a_report = await _dispatcher(ws, a_sender, mailer=mailer, storage=storage).dispatch_tenant(
        ws.tenant_id
    )
    assert a_report.outcomes[a_item] == "sent"
    assert b_item not in a_report.outcomes
    assert a_report.outcomes[member_item] == "sent"
    assert [m.to for m in a_sender.delivered.values()] == [(RM,)]
    [member_mail] = [e for k, e in mailer.sent.items() if k.startswith("report_schedule_run:")]
    assert member_mail.to == owner_email
