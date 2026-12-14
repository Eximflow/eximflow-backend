"""Builders for the member WhatsApp tests (#659): #124's fake port switched on, linking a member's
phone through the API and the outbox, the forward service on the fakes, and inbound events."""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import text

from app.clients.composio.fake import FakeComposioClient
from app.clients.mailer.fake import FakeSystemMailer
from app.clients.mailer.sender import NotificationEmailSender
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.owner_whatsapp.base import InboundEvent
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.queue.fake import FakeTaskQueue
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import ActorType
from app.core.owner_whatsapp_constants import OWNER_WHATSAPP_SEND_KIND, InboundKind
from app.core.record_constants import NOTIFICATION_EMAIL_KIND
from app.core.tenancy import TenantContext
from app.db.session import system_session, tenant_session
from app.services.ai_feature_service import AIFeatureGate
from app.services.intake_service import IntakeService
from app.services.member_whatsapp.forwards import MemberForwardService
from app.services.outbox_dispatcher import OutboxDispatcher
from app.services.owner_channel_delivery import OwnerWhatsAppSender
from tests.integration.conftest import Workspace

API = "/api/v1"
LINK = f"{API}/me/channels/whatsapp"
VERIFY = f"{API}/me/channels/whatsapp/verify"
HOOK = f"{API}/webhooks/owner-whatsapp"
SECRET = "synthetic-member-whatsapp-secret"


def phone() -> str:
    return "+9715" + "".join(secrets.choice("0123456789") for _ in range(8))


def ctx_of(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def rows(ws: Workspace, sql: str, **params: Any) -> list[Any]:
    async with tenant_session(ctx_of(ws), ws.sessions) as s:
        return list((await s.execute(text(sql), params)).all())


async def global_rows(ws: Workspace, sql: str, **params: Any) -> list[Any]:
    """`user_channels` is global (no RLS)."""
    async with system_session(ws.sessions) as s:
        return list((await s.execute(text(sql), params)).all())


async def global_exec(ws: Workspace, sql: str, **params: Any) -> None:
    async with system_session(ws.sessions) as s:
        await s.execute(text(sql), params)


async def _dispatch(ws: Workspace, fake: FakeOwnerWhatsApp) -> None:
    await OutboxDispatcher.on_sessions(
        ws.sessions,
        FakeMessagingSender(),
        MemoryRateLimiter(),
        actions={
            OWNER_WHATSAPP_SEND_KIND: OwnerWhatsAppSender(ws.sessions, fake, language="en"),
            NOTIFICATION_EMAIL_KIND: NotificationEmailSender(FakeSystemMailer()),
        },
    ).dispatch_tenant(ws.tenant_id)


async def link(
    client: httpx.AsyncClient,
    ws: Workspace,
    fake: FakeOwnerWhatsApp,
    headers: dict[str, str] | None = None,
) -> tuple[str, uuid.UUID]:
    """Link and verify a new number for the caller; returns (number, user id)."""
    number = phone()
    r = await client.post(LINK, json={"phone": number}, headers=headers or ws.headers())
    assert r.status_code == 202, r.text
    await _dispatch(ws, fake)
    sent = [m for m in fake.sent if m.to == number and m.template == "link_code"]
    assert sent, fake.sent
    r = await client.post(
        VERIFY, json={"code": sent[-1].params[0]}, headers=headers or ws.headers()
    )
    assert r.status_code == 200, r.text
    assert r.json()["verified"] is True
    [(user_id,)] = await global_rows(
        ws,
        "SELECT user_id FROM user_channels WHERE address = :a AND revoked_at IS NULL",
        a=number,
    )
    return number, user_id


def forward_service(
    ws: Workspace, fake: FakeOwnerWhatsApp, queue: FakeTaskQueue, storage: FakeStorage
) -> MemberForwardService:
    return MemberForwardService(
        ws.sessions,
        intake=IntakeService(ws.sessions, storage=storage, composio=FakeComposioClient()),
        port=fake,
        features=AIFeatureGate.on(ws.sessions),
        queue=queue,
    )


def event(number: str, *, at: datetime | None = None, **extra: Any) -> InboundEvent:
    data: dict[str, Any] = {
        "provider_message_id": f"wamid.{uuid.uuid4().hex}",
        "from_number": number,
        "kind": InboundKind.TEXT,
        "received_at": at or clock.now(),
        "text": "Please check EXP-0107",
    }
    data.update(extra)
    return InboundEvent.model_validate(data)


class RecordingLog:
    def __init__(self) -> None:
        self.lines: list[tuple[str, dict[str, Any]]] = []

    def info(self, name: str, **kw: Any) -> None:
        self.lines.append((name, kw))

    def warning(self, name: str, **kw: Any) -> None:
        self.lines.append((name, kw))
