"""#1092 on the real database: erasing a user's number (explicitly or by the hourly purge) cancels
their pending owner-WhatsApp outbox items and masks `payload.to` on every item of the link; other
users' items and other kinds are untouched."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.core import clock
from app.core.constants import ActorType, OutboxStatus
from app.core.owner_whatsapp_constants import (
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    QUIET_RELEASE_TIMER,
)
from app.core.tenancy import TenantContext
from app.db.session import system_session, tenant_session
from app.models.outbox import OutboxItem, Timer
from app.models.owner_channel import UserChannel
from app.repositories.reliability import OutboxRepository, TimerRepository
from app.services.maintenance_service import MaintenanceService, MaintenanceSettings
from app.services.owner_channel_erasure import OwnerChannelErasure
from tests.integration.conftest import Workspace

pytestmark = pytest.mark.asyncio

NUMBER = "+971501239901"
OTHER_NUMBER = "+971501239902"
MASKED = "+97******9901"


async def _link(ws: Workspace, address: str, *, revoked_days: int | None = None) -> uuid.UUID:
    now = clock.now()
    async with system_session(ws.sessions) as s:
        row = UserChannel(
            user_id=ws.owner_id,
            channel="whatsapp",
            address=address,
            verified_at=now,
            opted_in_at=now,
            revoked_at=None if revoked_days is None else now - timedelta(days=revoked_days),
            active_tenant_id=ws.tenant_id,
        )
        s.add(row)
        await s.flush()
        return row.id


async def _item(
    ws: Workspace, link: uuid.UUID, to: str, status: OutboxStatus, *, kind: str | None = None
) -> uuid.UUID:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        item = await OutboxRepository(s).enqueue(
            tenant_id=ws.tenant_id,
            kind=kind or OWNER_WHATSAPP_SEND_KIND,
            payload={"to": to, "text": "hello"},
            idempotency_key=f"t1092-{uuid.uuid4()}",
            now=clock.now(),
            subject_type=OWNER_WHATSAPP_SUBJECT,
            subject_id=link,
        )
        item.status = status.value
        return item.id


async def _rows(ws: Workspace) -> dict[uuid.UUID, OutboxItem]:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        return {i.id: i for i in (await s.execute(select(OutboxItem))).scalars()}


def _assert_no_number(rows: dict[uuid.UUID, OutboxItem], ids: list[uuid.UUID]) -> None:
    for i in ids:
        dumped = json.dumps(rows[i].payload)
        assert NUMBER not in dumped


async def _seed(ws: Workspace) -> dict[str, Any]:
    link = await _link(ws, NUMBER, revoked_days=None)
    ids = {
        "pending": await _item(ws, link, NUMBER, OutboxStatus.PENDING),
        "failed": await _item(ws, link, NUMBER, OutboxStatus.FAILED),
        "sent": await _item(ws, link, NUMBER, OutboxStatus.SENT),
        "other_kind": await _item(ws, link, NUMBER, OutboxStatus.PENDING, kind="email.send"),
    }
    return {"link": link, "ids": ids}


async def test_ac_erase_masks_and_cancels(ws: Workspace, other_ws: Workspace) -> None:
    seeded = await _seed(ws)
    ids = seeded["ids"]
    foreign_link = await _link(other_ws, OTHER_NUMBER)
    foreign = await _item(other_ws, foreign_link, OTHER_NUMBER, OutboxStatus.PENDING)

    assert await OwnerChannelErasure(ws.sessions).erase_user_channels(ws.owner_id) == 1

    rows = await _rows(ws)
    _assert_no_number(rows, [ids["pending"], ids["failed"], ids["sent"]])
    for key in ("pending", "failed", "sent"):
        assert rows[ids[key]].payload["to"] == MASKED
    assert rows[ids["pending"]].status == OutboxStatus.CANCELLED.value
    assert rows[ids["failed"]].status == OutboxStatus.FAILED.value
    assert rows[ids["sent"]].status == OutboxStatus.SENT.value
    # Another user's item is untouched.
    assert (await _rows(other_ws))[foreign].payload["to"] == OTHER_NUMBER
    assert (await _rows(other_ws))[foreign].status == OutboxStatus.PENDING.value
    # Idempotent.
    assert await OwnerChannelErasure(ws.sessions).erase_user_channels(ws.owner_id) == 0
    assert (await _rows(ws))[ids["sent"]].payload["to"] == MASKED


async def test_ac_purge_masks_outbox_for_old_revoked(ws: Workspace) -> None:
    link = await _link(ws, NUMBER, revoked_days=40)
    pending = await _item(ws, link, NUMBER, OutboxStatus.PENDING)
    sent = await _item(ws, link, NUMBER, OutboxStatus.SENT)
    service = MaintenanceService(
        ws.sessions,
        MaintenanceSettings(user_channel_revoked_retention=timedelta(days=30)),
    )

    assert (await service.purge(now=clock.now())).user_channels >= 1

    rows = await _rows(ws)
    _assert_no_number(rows, [pending, sent])
    assert rows[pending].payload["to"] == MASKED
    assert rows[pending].status == OutboxStatus.CANCELLED.value
    assert rows[sent].status == OutboxStatus.SENT.value


async def test_ac_erase_cancels_and_masks_quiet_release_timers(ws: Workspace) -> None:
    link = await _link(ws, NUMBER)
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    key = f"t1092-{uuid.uuid4()}"
    async with tenant_session(ctx, ws.sessions) as s:
        timer = await TimerRepository(s).schedule(
            tenant_id=ws.tenant_id,
            kind=QUIET_RELEASE_TIMER,
            subject_type=OWNER_WHATSAPP_SUBJECT,
            subject_id=link,
            due_at=clock.now() + timedelta(hours=3),
            payload={"idempotency_key": key, "item": {"to": NUMBER, "text": "hello"}},
            dedupe_key=key,
        )
        timer_id = timer.id

    await OwnerChannelErasure(ws.sessions).erase_user_channels(ws.owner_id)

    async with tenant_session(ctx, ws.sessions) as s:
        row = await s.get(Timer, timer_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.payload["item"]["to"] == MASKED
        assert NUMBER not in json.dumps(row.payload)
    rows = await _rows(ws)
    assert all(NUMBER not in json.dumps(i.payload) for i in rows.values())
