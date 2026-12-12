"""Retention of linked numbers (#1076), without a database: the window comes from settings, the
erasure entry point logs the user and the count but never a number, and an erased link masks to
nothing. The database behaviour is in tests/integration/owner_channel/test_retention.py."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.config import get_settings
from app.repositories.owner_channel import ErasableLink
from app.services import owner_channel_erasure
from app.services.maintenance_service import MaintenanceSettings, PurgeReport
from app.services.owner_channel_erasure import OwnerChannelErasure
from app.services.owner_channel_service import mask_address


def test_retention_defaults_to_thirty_days(monkeypatch: pytest.MonkeyPatch) -> None:
    assert get_settings().user_channel_revoked_retention_days == 30
    assert MaintenanceSettings().user_channel_revoked_retention == timedelta(days=30)
    assert PurgeReport().user_channels == 0


def test_erased_link_masks_to_nothing() -> None:
    assert mask_address(None) == ""
    assert mask_address("+919820012345") == "+91******2345"


async def test_ac5_erasure_logs_user_and_count_not_the_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class FakeRepo:
        def __init__(self, _db: object) -> None: ...

        async def revoke_for_user(self, user_id: uuid.UUID, at: datetime) -> None:
            seen.update(user_id=user_id, at=at)

        async def holding_for_user(self, user_id: uuid.UUID) -> list[ErasableLink]:
            return [ErasableLink(uuid.uuid4(), user_id, "+971501234567")]

        async def blank_ids(self, ids: list[uuid.UUID], at: datetime) -> int:
            return 2

    class FakeMemberships:
        def __init__(self, _db: object) -> None: ...

        async def workspaces_for_user(self, user_id: uuid.UUID) -> list[object]:
            return []

    @asynccontextmanager
    async def fake_session(_sessions: object) -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(owner_channel_erasure, "UserChannelRepository", FakeRepo)
    monkeypatch.setattr(owner_channel_erasure, "MembershipRepository", FakeMemberships)
    monkeypatch.setattr(owner_channel_erasure, "system_session", fake_session)
    # Record on the module's own logger: structlog caches loggers on first use, so
    # capture_logs() misses events when another test already used this logger (train V).
    logs: list[dict[str, Any]] = []

    class RecordingLog:
        def info(self, event: str, **kw: Any) -> None:
            logs.append({"event": event, **kw})

    monkeypatch.setattr(owner_channel_erasure, "log", RecordingLog())
    user = uuid.uuid4()
    at = datetime(2026, 12, 12, tzinfo=UTC)
    assert await OwnerChannelErasure(object()).erase_user_channels(user, at=at) == 2  # type: ignore[arg-type]
    assert seen == {"user_id": user, "at": at}
    events = [e for e in logs if e["event"] == "user_channels_erased"]
    assert len(events) == 1
    assert (events[0]["user_id"], events[0]["count"]) == (str(user), 2)
    assert "address" not in events[0]
