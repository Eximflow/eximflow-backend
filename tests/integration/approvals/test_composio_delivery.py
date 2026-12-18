"""End to end on Postgres (ADR 0040): approved approval -> outbox item -> dispatcher -> Composio
messaging sender -> channel adapter (fake Composio) -> provider message id recorded; and a worker
killed mid-send never sends twice, with only the durable sent-key record to rely on. ADR 0108:
attached documents are read under the tenant, staged and sent with the message; WhatsApp sends a
document by media id and template variables as components."""

from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta
from typing import Any

import pytest
from pydantic import JsonValue
from sqlalchemy import select, update

from app.clients.channels.composio import ComposioMessagingSender
from app.clients.composio.base import ToolResult, Tools
from app.clients.composio.fake import FakeComposioClient
from app.clients.messaging.composio import ComposioOutboundSender
from app.clients.messaging.fake import SimulatedCrashError
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.approval_constants import MESSAGE_OUTBOX_KIND, ActionType
from app.core.constants import ActorType, Role
from app.core.exceptions import NotFoundError, PermissionDeniedError
from app.core.integration_constants import ConnectionHealth, ConnectionStatus
from app.core.permissions import ROLE_PERMISSIONS, Permission
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.delivery import OutboundSend
from app.models.document import Document
from app.models.integration import IntegrationConnection
from app.models.membership import Membership
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories
from app.repositories.document import DocumentRepository
from app.repositories.subjects import SubjectRepository
from app.schemas.approval import ApproveRequest
from app.services.approval_service import ApprovalService
from app.services.delivery_service import DocumentAttachments, SendingConnections, SentKeyService
from app.services.integration_service import connection_resolver
from app.services.message_service import MessageService
from app.services.outbox_dispatcher import DispatchSettings, OutboxDispatcher
from app.services.subject_access import SubjectAccess
from tests.integration.approvals.conftest import (
    Recipient,
    actor,
    human_ctx,
    make_recipient,
    mark_contacted,
    proposal,
    propose,
)
from tests.integration.conftest import Workspace

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

LEASE = timedelta(minutes=5)


def sys_ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


class CrashingComposio(FakeComposioClient):
    """Gmail accepts the message, then the worker dies before anything is recorded."""

    crash_once: bool = True

    async def execute(
        self, slug: str, *, account_id: str, arguments: dict[str, JsonValue]
    ) -> ToolResult:
        result = await super().execute(slug, account_id=account_id, arguments=arguments)
        if self.crash_once:
            self.crash_once = False
            raise SimulatedCrashError("worker killed after the provider accepted")
        return result


class CrashAfterRecord(SentKeyService):
    """The receipt is stored, then the worker dies before the outbox item is marked sent."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.crashed: list[str] = []

    async def record_sent(self, *args: object, **kwargs: object) -> str:  # type: ignore[override]
        message_id = await super().record_sent(*args, **kwargs)  # type: ignore[arg-type]
        if not self.crashed:
            self.crashed.append(message_id)
            raise SimulatedCrashError("worker killed after recording the receipt")
        return message_id


async def gmail_connection(
    ws: Workspace, provider: str = "gmail", ref: str | None = None
) -> uuid.UUID:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        row = IntegrationConnection(
            tenant_id=ws.tenant_id,
            provider=provider,
            status=ConnectionStatus.ACTIVE.value,
            health=ConnectionHealth.OK.value,
            composio_account_id=f"ca_{uuid.uuid4().hex[:10]}",
            provider_account_ref=ref,
        )
        s.add(row)
        await s.flush()
        return row.id


def dispatcher(
    ws: Workspace,
    composio: FakeComposioClient,
    keys: SentKeyService | None = None,
    storage: FakeStorage | None = None,
) -> OutboxDispatcher:
    sender = ComposioOutboundSender(
        ComposioMessagingSender(
            composio,
            connection_resolver(ws.sessions),
            DocumentAttachments(ws.sessions, storage or FakeStorage()),
        ),
        SendingConnections(ws.sessions),
        keys or SentKeyService(ws.sessions, stale_after=LEASE),
    )
    return OutboxDispatcher.on_sessions(
        ws.sessions,
        sender,
        MemoryRateLimiter(),
        settings=DispatchSettings(max_attempts=3, rate_limit=100, lease=LEASE),
        rand=lambda: 0.5,
    )


async def approved_item(ws: Workspace, r: Recipient) -> uuid.UUID:
    a = (await propose(ws, proposal(r))).approval
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:
        read = await ApprovalService(ctx, ApprovalRepositories.on(s)).approve(
            a.id, ApproveRequest(), owner
        )
    assert read.outbox_item_id is not None
    return read.outbox_item_id


async def outbox_item(ws: Workspace, item_id: uuid.UUID) -> OutboxItem:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        found = await s.get(OutboxItem, item_id)
        assert found is not None
        return found


async def send_record(ws: Workspace, key: str) -> OutboundSend:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        row = (
            await s.execute(select(OutboundSend).where(OutboundSend.idempotency_key == key))
        ).scalar_one()
        return row


@pytest.fixture
async def forwarder(ws: Workspace) -> Recipient:
    r = await make_recipient(ws)
    await mark_contacted(ws, r)
    return r


async def test_approved_message_goes_out_through_composio_and_is_recorded(
    ws: Workspace, forwarder: Recipient
) -> None:
    connection = await gmail_connection(ws)
    item_id = await approved_item(ws, forwarder)
    composio = FakeComposioClient()

    report = await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)

    assert report.sent == 1
    [call] = composio.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
    assert call.arguments["recipient_email"] == forwarder.email
    assert call.arguments["subject"] == "SI for EXP-0418"
    sent = await outbox_item(ws, item_id)
    assert (sent.status, sent.provider_message_id) == ("sent", "msg_1")
    record = await send_record(ws, sent.idempotency_key)
    assert (record.status, record.provider_message_id) == ("sent", "msg_1")
    assert (record.provider, record.connection_id, record.attempts) == ("gmail", connection, 1)


async def test_without_a_connected_mailbox_the_item_fails_visibly(
    ws: Workspace, forwarder: Recipient
) -> None:
    item_id = await approved_item(ws, forwarder)
    composio = FakeComposioClient()
    report = await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)
    assert report.failed == 1
    failed = await outbox_item(ws, item_id)
    assert (failed.status, failed.last_error) == ("failed", "no_connection")
    assert composio.executed == []
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        event = (
            await s.execute(
                select(DomainEvent).where(
                    DomainEvent.subject_id == item_id, DomainEvent.type == "outbox.failed"
                )
            )
        ).scalar_one()
    assert "Integrations" in event.payload["reason"]


async def test_crash_after_the_provider_accepted_never_sends_twice(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws)
    item_id = await approved_item(ws, forwarder)
    composio = CrashingComposio()

    with pytest.raises(SimulatedCrashError):
        await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)
    stuck = await outbox_item(ws, item_id)
    assert stuck.status == "dispatching"
    assert (await send_record(ws, stuck.idempotency_key)).status == "sending"

    # Before the lease ends nothing is re-claimed.
    assert (await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)).claimed == 0

    clock.advance(LEASE + timedelta(seconds=1))
    report = await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)

    assert len(composio.executed) == 1  # sent exactly once
    assert report.failed == 1
    final = await outbox_item(ws, item_id)
    assert (final.status, final.last_error) == ("failed", "delivery_unconfirmed")
    assert (await send_record(ws, final.idempotency_key)).status == "unconfirmed"
    # Later scans leave it alone.
    clock.advance(timedelta(hours=2))
    assert (await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)).claimed == 0
    assert len(composio.executed) == 1


async def test_crash_after_recording_the_receipt_replays_it(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws)
    item_id = await approved_item(ws, forwarder)
    composio = FakeComposioClient()
    keys = CrashAfterRecord(ws.sessions, stale_after=LEASE)

    with pytest.raises(SimulatedCrashError):
        await dispatcher(ws, composio, keys).dispatch_tenant(ws.tenant_id)
    assert (await outbox_item(ws, item_id)).status == "dispatching"

    clock.advance(LEASE + timedelta(seconds=1))
    report = await dispatcher(ws, composio, keys).dispatch_tenant(ws.tenant_id)

    assert report.sent == 1
    assert len(composio.executed) == 1
    final = await outbox_item(ws, item_id)
    assert (final.status, final.provider_message_id) == ("sent", keys.crashed[0])
    assert final.attempts == 2


async def test_integration_disconnect_items_are_carried_out_by_the_channel_adapter(
    ws: Workspace,
) -> None:
    composio = FakeComposioClient()
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        repos = ApprovalRepositories.on(s)
        item = await repos.outbox.enqueue(
            tenant_id=ws.tenant_id,
            kind="integration.disconnect",
            payload={"connection_id": str(uuid.uuid4()), "account_id": "ca_gone"},
            idempotency_key=f"integration.disconnect:{uuid.uuid4()}",
            now=clock.now(),
        )
    d = OutboxDispatcher.on_sessions(
        ws.sessions,
        ComposioOutboundSender(
            ComposioMessagingSender(composio, connection_resolver(ws.sessions)),
            SendingConnections(ws.sessions),
            SentKeyService(ws.sessions, stale_after=LEASE),
        ),
        MemoryRateLimiter(),
        actions={
            "integration.disconnect": ComposioMessagingSender(
                composio, connection_resolver(ws.sessions)
            )
        },
    )
    report = await d.dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    assert composio.deleted == ["ca_gone"]
    done = await outbox_item(ws, item.id)
    assert done.status == "sent"


# ---------------------------------------------------------------- attachments (ADR 0108)


async def stored_document(
    ws: Workspace,
    storage: FakeStorage,
    content: bytes,
    *,
    name: str = "INV-0418.pdf",
    mime: str = "application/pdf",
    archived: bool = False,
    tamper: bool = False,
    code: str = "CI",
) -> uuid.UUID:
    doc_id = uuid.uuid4()
    digest = hashlib.sha256(content).hexdigest()
    key = f"documents/{digest[:2]}/{digest}"
    await storage.put(sys_ctx(ws), key, b"changed" if tamper else content, mime)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        s.add(
            Document(
                id=doc_id,
                tenant_id=ws.tenant_id,
                lineage_id=doc_id,
                document_type_code=code,
                source="received",
                status="in_review",
                storage_key=key,
                sha256=digest,
                mime_type=mime,
                size_bytes=len(content),
                original_filename=name,
                archived_at=clock.now() if archived else None,
            )
        )
    return doc_id


async def approved_with(
    ws: Workspace,
    r: Recipient,
    documents: list[uuid.UUID],
    approver: dict[str, str] | None = None,
) -> uuid.UUID:
    data = proposal(
        r,
        action_type=ActionType.SEND_MESSAGE,
        payload={
            "subject": "Invoice and packing list for EXP-0418",
            "body": "Hi Ravi, please find the invoice and packing list attached. Thanks.",
            "attachments": [str(d) for d in documents],
        },
    )
    a = (await propose(ws, data)).approval
    person = await actor(ws, approver)
    ctx = human_ctx(ws, person)
    async with tenant_session(ctx, ws.sessions) as s:
        read = await ApprovalService(ctx, ApprovalRepositories.on(s)).approve(
            a.id, ApproveRequest(), person
        )
    assert read.outbox_item_id is not None
    return read.outbox_item_id


async def test_approved_documents_are_staged_and_sent_with_the_email(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws)
    storage = FakeStorage()
    invoice = await stored_document(ws, storage, b"%PDF-1.7 synthetic invoice")
    packing = await stored_document(
        ws,
        storage,
        b"PK synthetic packing list",
        name="PL/0418.xlsx",
        mime="application/vnd.ms-excel",
    )
    item_id = await approved_with(ws, forwarder, [invoice, packing])
    composio = FakeComposioClient()

    report = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)

    assert report.sent == 1
    assert [(s.tool_slug, s.content, s.file.name) for s in composio.staged] == [
        (Tools.GMAIL_SEND_EMAIL, b"%PDF-1.7 synthetic invoice", "INV-0418.pdf"),
        (Tools.GMAIL_SEND_EMAIL, b"PK synthetic packing list", "PL0418.xlsx"),
    ]
    [call] = composio.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
    assert call.arguments["recipient_email"] == forwarder.email
    assert call.arguments["attachment"] == [s.file.as_argument() for s in composio.staged]
    sent = await outbox_item(ws, item_id)
    assert sent.status == "sent"


async def test_a_document_whose_bytes_changed_is_not_sent(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws)
    storage = FakeStorage()
    doc = await stored_document(ws, storage, b"%PDF-1.7 approved bytes", tamper=True)
    item_id = await approved_with(ws, forwarder, [doc])
    composio = FakeComposioClient()

    report = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)

    assert report.failed == 1
    failed = await outbox_item(ws, item_id)
    assert (failed.status, failed.last_error) == ("failed", "attachment_unavailable")
    assert composio.executed == []
    assert (await send_record(ws, failed.idempotency_key)).status == "failed"


async def test_a_staging_outage_is_retried_and_sends_once(
    ws: Workspace, forwarder: Recipient
) -> None:
    from app.clients.composio.base import ComposioUnavailableError

    await gmail_connection(ws)
    storage = FakeStorage()
    doc = await stored_document(ws, storage, b"%PDF-1.7 synthetic invoice")
    item_id = await approved_with(ws, forwarder, [doc])
    composio = FakeComposioClient()
    composio.stage_failures.append(ComposioUnavailableError("presign 503", not_sent=True))

    first = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)
    assert first.retried == 1
    waiting = await outbox_item(ws, item_id)
    assert (waiting.status, waiting.last_error) == ("pending", "provider_unavailable")
    assert (await send_record(ws, waiting.idempotency_key)).status == "failed"

    clock.advance(timedelta(hours=1))
    second = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)
    assert second.sent == 1
    assert len(composio.executed) == 1
    assert len(composio.staged) == 1


async def whatsapp_item(ws: Workspace, r: Recipient, message: dict[str, Any]) -> uuid.UUID:
    """A queued WhatsApp message as the composer writes it (ADR 0096)."""
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        item = await ApprovalRepositories.on(s).outbox.enqueue(
            tenant_id=ws.tenant_id,
            kind=MESSAGE_OUTBOX_KIND,
            payload={
                "summary": "WhatsApp to BlueWave",
                "channel": "whatsapp",
                "recipient": {
                    "party_id": str(r.party_id),
                    "contact_ids": [str(r.contact_id)],
                    "addresses": ["+4915100000001"],
                },
                "message": message,
            },
            idempotency_key=f"message:{uuid.uuid4()}",
            now=clock.now(),
        )
        return item.id


async def test_a_whatsapp_document_is_uploaded_and_sent_by_media_id(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws, "whatsapp", ref="pn-1")
    storage = FakeStorage()
    doc = await stored_document(ws, storage, b"%PDF-1.7 synthetic BL", name="BL-0418.pdf")
    item_id = await whatsapp_item(
        ws, forwarder, {"body": "BL copy for EXP-0418", "attachments": [str(doc)]}
    )
    composio = FakeComposioClient()
    composio.push(Tools.WHATSAPP_UPLOAD_MEDIA, ToolResult(successful=True, data={"id": "m-1"}))
    composio.push(
        Tools.WHATSAPP_SEND_MEDIA_BY_ID,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.out1"}]}),
    )

    report = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)

    assert report.sent == 1
    upload, send = composio.executed
    assert upload.arguments["file_to_upload"] == composio.staged[0].file.as_argument()
    assert send.arguments == {
        "phone_number_id": "pn-1",
        "to_number": "4915100000001",
        "media_id": "m-1",
        "media_type": "document",
        "filename": "BL-0418.pdf",
        "caption": "BL copy for EXP-0418",
    }
    sent = await outbox_item(ws, item_id)
    assert (sent.status, sent.provider_message_id) == ("sent", "wamid.out1")


async def test_a_whatsapp_template_goes_out_with_its_variables(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws, "whatsapp", ref="pn-1")
    await whatsapp_item(
        ws,
        forwarder,
        {
            "body": "Your shipment EXP-0418 is booked on MSC ARIES.",
            "whatsapp_template": {
                "name": "shipment_booked",
                "language": "en",
                "parameters": ["EXP-0418", "MSC ARIES"],
            },
        },
    )
    composio = FakeComposioClient()
    report = await dispatcher(ws, composio).dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    [call] = composio.executed
    assert call.slug == Tools.WHATSAPP_SEND_TEMPLATE
    assert call.arguments["components"] == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": "EXP-0418"},
                {"type": "text", "text": "MSC ARIES"},
            ],
        }
    ]


async def test_document_attachments_read_only_the_tenants_live_documents(
    ws: Workspace, other_ws: Workspace
) -> None:
    storage = FakeStorage()
    live = await stored_document(ws, storage, b"%PDF live", name="../../etc/INV.pdf")
    archived = await stored_document(ws, storage, b"%PDF archived", archived=True)
    foreign = await stored_document(other_ws, storage, b"%PDF other tenant")
    load = DocumentAttachments(ws.sessions, storage)

    file = await load(sys_ctx(ws), live)
    assert file is not None
    assert (file.filename, file.mime_type, file.content) == (
        "etcINV.pdf",
        "application/pdf",
        b"%PDF live",
    )
    assert await load(sys_ctx(ws), archived) is None
    assert await load(sys_ctx(ws), foreign) is None  # RLS: another tenant's document
    assert await load(sys_ctx(ws), uuid.uuid4()) is None


# ---------------------------------------------------------------- supplier costs (ADR 0025)

NO_COSTS = ROLE_PERMISSIONS[Role.OPERATIONS] - {Permission.TRADE_WRITE, Permission.FINANCE_READ}


async def test_a_supplier_po_goes_out_when_its_sender_may_see_costs(
    ws: Workspace, forwarder: Recipient
) -> None:
    await gmail_connection(ws)
    storage = FakeStorage()
    po = await stored_document(ws, storage, b"%PDF supplier PO", code="SUPPLIER_PO")
    ops = await ws.add_member(Role.OPERATIONS)
    item_id = await approved_with(ws, forwarder, [po], approver=ops)
    composio = FakeComposioClient()
    report = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    assert [s.content for s in composio.staged] == [b"%PDF supplier PO"]
    assert (await outbox_item(ws, item_id)).status == "sent"


async def test_a_supplier_po_is_not_sent_once_its_sender_may_not_see_costs(
    ws: Workspace, forwarder: Recipient
) -> None:
    """A scheduled or delayed send outlives a role change; the adapter reads documents as the
    system, so the dispatcher re-checks the person who decided before anything is staged."""
    await gmail_connection(ws)
    storage = FakeStorage()
    po = await stored_document(ws, storage, b"%PDF supplier PO", code="SUPPLIER_PO")
    invoice = await stored_document(ws, storage, b"%PDF invoice")
    ops_headers = await ws.add_member(Role.OPERATIONS)
    ops = await actor(ws, ops_headers)
    blocked = await approved_with(ws, forwarder, [invoice, po], approver=ops_headers)
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Membership)
            .where(Membership.user_id == ops.user_id)
            .values(role=Role.VIEWER.value)
        )
    composio = FakeComposioClient()

    report = await dispatcher(ws, composio, storage=storage).dispatch_tenant(ws.tenant_id)

    assert report.failed == 1
    failed = await outbox_item(ws, blocked)
    assert (failed.status, failed.last_error) == ("failed", "costs_hidden")
    assert composio.staged == []
    assert composio.executed == []


async def test_a_person_who_may_not_see_costs_can_neither_attach_nor_approve_a_supplier_po(
    ws: Workspace,
) -> None:
    """With today's roles only viewers lack cost visibility and they can't send; the composer and
    the approval still read attachments through the record framework's check."""
    storage = FakeStorage()
    po = await stored_document(ws, storage, b"%PDF supplier PO", code="SUPPLIER_PO")
    invoice = await stored_document(ws, storage, b"%PDF invoice")
    owner = await actor(ws)
    limited = owner.model_copy(update={"permissions": NO_COSTS})
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:

        def composer(permissions: frozenset[Permission]) -> MessageService:
            return MessageService(
                ctx, owner, SubjectAccess(permissions, SubjectRepository(s)),
                None, None, None, None, None, DocumentRepository(s), None, None,  # type: ignore[arg-type]
            )  # fmt: skip

        with pytest.raises(PermissionDeniedError) as denied:
            await composer(NO_COSTS)._attachments([po])
        assert denied.value.details == {"code": "costs_hidden"}
        assert [d.id for d in await composer(NO_COSTS)._attachments([invoice])] == [invoice]
        assert [d.id for d in await composer(owner.permissions)._attachments([po])] == [po]

        approvals = ApprovalService(ctx, ApprovalRepositories.on(s))
        with pytest.raises(PermissionDeniedError):
            await approvals._check_attachments({"attachments": [str(invoice), str(po)]}, limited)
        await approvals._check_attachments({"attachments": [str(invoice)]}, limited)
        await approvals._check_attachments({"attachments": [str(po)]}, owner)
        with pytest.raises(NotFoundError):
            await approvals._check_attachments({"attachments": [str(uuid.uuid4())]}, owner)
