"""Retention of linked numbers (#1076) on the real database: the hourly purge blanks links revoked
past the window, `erase_user_channels` blanks a user's links at once and is idempotent, an erased
number can be linked again, and no number reaches a log line."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

from app.core import clock
from app.db.session import system_session
from app.models.owner_channel import UserChannel
from app.repositories.owner_channel import UserChannelRepository
from app.services.maintenance_service import MaintenanceService, MaintenanceSettings
from app.services.owner_channel_erasure import OwnerChannelErasure
from tests.integration.conftest import Workspace, WorkspaceFactory

pytestmark = pytest.mark.asyncio

RETENTION = timedelta(days=30)


async def _link(
    ws: Workspace,
    address: str,
    *,
    revoked_at: datetime | None,
    verified: bool = True,
    tenant: bool = True,
) -> uuid.UUID:
    async with system_session(ws.sessions) as s:
        row = UserChannel(
            user_id=ws.owner_id,
            channel="whatsapp",
            address=address,
            verified_at=clock.now() if verified else None,
            opted_in_at=clock.now(),
            locale="en",
            verification_hash="a" * 64 if revoked_at is None else None,
            verification_expires_at=clock.now() if revoked_at is None else None,
            verification_attempts=2,
            revoked_at=revoked_at,
            active_tenant_id=ws.tenant_id if tenant else None,
        )
        s.add(row)
        await s.flush()
        return row.id


async def _row(ws: Workspace, link_id: uuid.UUID) -> dict[str, Any]:
    async with system_session(ws.sessions) as s:
        result = await s.execute(
            text(
                "SELECT address, address_erased_at, verification_hash, verification_expires_at,"
                " verification_attempts, locale, opted_in_at, revoked_at, active_tenant_id,"
                " version FROM user_channels WHERE id = :i"
            ),
            {"i": link_id},
        )
        return dict(result.mappings().one())


def _service(ws: Workspace) -> MaintenanceService:
    return MaintenanceService(
        ws.sessions, MaintenanceSettings(user_channel_revoked_retention=RETENTION)
    )


async def test_ac2_purge_blanks_only_old_revoked(
    ws: Workspace, other_ws: Workspace, make_workspace: WorkspaceFactory
) -> None:
    third = await make_workspace()
    now = clock.now()
    old = await _link(ws, "+971501234567", revoked_at=now - timedelta(days=31))
    recent = await _link(other_ws, "+971501234568", revoked_at=now - timedelta(days=29))
    live = await _link(third, "+971501234569", revoked_at=None)
    version = (await _row(ws, old))["version"]

    report = await _service(ws).purge(now=now)

    assert report.user_channels >= 1  # the table is shared on the xdist worker
    blanked = await _row(ws, old)
    assert blanked["address"] is None
    assert blanked["address_erased_at"] == now
    assert blanked["verification_hash"] is None
    assert blanked["verification_expires_at"] is None
    assert blanked["verification_attempts"] == 0
    assert blanked["locale"] is None
    assert blanked["opted_in_at"] is None
    assert blanked["active_tenant_id"] is None
    assert blanked["version"] == version + 1
    assert (await _row(other_ws, recent))["address"] == "+971501234568"
    assert (await _row(third, live))["address"] == "+971501234569"
    # A second purge finds nothing more.
    assert (await _service(ws).purge(now=now)).user_channels == 0


async def test_ac2_purge_batches(ws: Workspace, other_ws: Workspace) -> None:
    now = clock.now()
    a = await _link(ws, "+971501230001", revoked_at=now - timedelta(days=40))
    b = await _link(other_ws, "+971501230002", revoked_at=now - timedelta(days=41))
    service = MaintenanceService(
        ws.sessions,
        MaintenanceSettings(user_channel_revoked_retention=RETENTION, webhook_purge_batch=1),
    )
    assert (await service.purge(now=now)).user_channels == 1
    assert (await service.purge(now=now)).user_channels == 1
    assert (await _row(ws, a))["address"] is None
    assert (await _row(other_ws, b))["address"] is None


async def test_ac3_erase_user_channels_idempotent(ws: Workspace, other_ws: Workspace) -> None:
    now = clock.now()
    live = await _link(ws, "+971501234571", revoked_at=None)
    old_revoked = await _link(ws, "+971501234572", revoked_at=now - timedelta(days=2))
    other = await _link(other_ws, "+971501234573", revoked_at=None)
    erasure = OwnerChannelErasure(ws.sessions)

    with capture_logs() as logs:
        assert await erasure.erase_user_channels(ws.owner_id, at=now) == 2
        assert await erasure.erase_user_channels(ws.owner_id, at=now) == 0

    for link in (live, old_revoked):
        row = await _row(ws, link)
        assert row["address"] is None
        assert row["address_erased_at"] == now
        assert row["revoked_at"] is not None
        assert row["active_tenant_id"] is None
        assert row["verification_hash"] is None
        assert row["locale"] is None
    assert (await _row(ws, live))["revoked_at"] == now
    assert (await _row(other_ws, other))["address"] == "+971501234573"
    events = [e for e in logs if e["event"] == "user_channels_erased"]
    assert [(e["user_id"], e["count"]) for e in events] == [
        (str(ws.owner_id), 2),
        (str(ws.owner_id), 0),
    ]


async def test_ac4_erased_number_relinkable_and_not_matched(
    ws: Workspace, other_ws: Workspace
) -> None:
    number = "+971501234574"
    await _link(ws, number, revoked_at=None)
    async with system_session(ws.sessions) as s:
        assert await UserChannelRepository(s).verified_by_address(number) is not None
    await OwnerChannelErasure(ws.sessions).erase_user_channels(ws.owner_id)
    async with system_session(ws.sessions) as s:
        assert await UserChannelRepository(s).verified_by_address(number) is None
    # Another user links the same number: the live-address unique index still holds.
    relinked = await _link(other_ws, number, revoked_at=None)
    async with system_session(ws.sessions) as s:
        found = await UserChannelRepository(s).verified_by_address(number)
    assert found is not None
    assert found.id == relinked


async def test_ac5_no_number_in_logs(ws: Workspace) -> None:
    number = "+971501234575"
    await _link(ws, number, revoked_at=clock.now() - timedelta(days=60))
    await _link(ws, "+971501234576", revoked_at=None)
    with capture_logs() as logs:
        await _service(ws).purge(now=clock.now())
        await OwnerChannelErasure(ws.sessions).erase_user_channels(ws.owner_id)
    assert logs
    for entry in logs:
        assert "+97150123457" not in repr(entry)
