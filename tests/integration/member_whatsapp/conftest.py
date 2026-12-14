"""Fixtures for the member WhatsApp tests (#659): #124's fake port switched on, with a fake
queue and storage behind the API."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI

from app.api.deps.base import get_object_storage, get_queue
from app.api.deps.owner_channel import get_owner_whatsapp_port
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core.config import get_settings
from app.services import notification_rules
from tests.integration.member_whatsapp.support import SECRET


@pytest.fixture
def owner_whatsapp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeOwnerWhatsApp]:
    """The channel is on (fake provider) for one test."""
    monkeypatch.setenv("OWNER_WHATSAPP_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_WHATSAPP_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    notification_rules.install()
    yield FakeOwnerWhatsApp(secret=SECRET.encode())
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def queue() -> FakeTaskQueue:
    return FakeTaskQueue()


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def app(
    app: FastAPI, owner_whatsapp: FakeOwnerWhatsApp, queue: FakeTaskQueue, storage: FakeStorage
) -> FastAPI:
    app.dependency_overrides[get_owner_whatsapp_port] = lambda: owner_whatsapp
    app.dependency_overrides[get_queue] = lambda: queue
    app.dependency_overrides[get_object_storage] = lambda: storage
    return app
