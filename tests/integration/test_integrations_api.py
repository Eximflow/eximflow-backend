"""Integrations API: list + health, connect via Composio link, sync, disconnect via the outbox."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.deps import get_composio_client
from app.clients.composio.base import ComposioUnavailableError
from app.clients.composio.fake import FakeComposioClient
from app.core.config import get_settings
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.outbox import OutboxItem
from tests.integration.conftest import Workspace
from tests.integration.inbox_support import ctx_of

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

URL = "/api/v1/integrations"


@pytest.fixture
def composio(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> FakeComposioClient:
    monkeypatch.setattr(
        get_settings(), "composio_auth_configs", {"gmail": "ac_gmail", "whatsapp": "ac_wa"}
    )
    fake = FakeComposioClient()
    app.dependency_overrides[get_composio_client] = lambda: fake
    return fake


async def test_overview_lists_every_provider(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    r = await client.get(URL, headers=ws.headers())
    assert r.status_code == 200
    providers = {p["provider"]: p for p in r.json()["providers"]}
    assert set(providers) == {"gmail", "outlook", "whatsapp"}
    assert providers["gmail"]["available"] is True
    assert providers["outlook"]["available"] is False
    assert providers["whatsapp"]["label"] == "WhatsApp Business"
    assert all(p["connected"] is False and p["connections"] == [] for p in providers.values())


async def test_connect_sync_and_disconnect(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    h = ws.headers()
    r = await client.post(f"{URL}/gmail/connect", headers=h)
    assert r.status_code == 201, r.text
    start = r.json()
    assert start["status"] == "pending"
    assert start["redirect_url"].startswith("https://connect.composio.example/")
    (account_id,) = composio.accounts
    assert composio.users[account_id] == str(ws.tenant_id)

    # Not finished yet: stays pending.
    r = await client.post(f"{URL}/gmail/sync", headers=h)
    gmail = next(p for p in r.json()["providers"] if p["provider"] == "gmail")
    assert gmail["connections"][0]["status"] == "pending"

    composio.activate(account_id)
    r = await client.post(f"{URL}/gmail/sync", headers=h)
    gmail = next(p for p in r.json()["providers"] if p["provider"] == "gmail")
    conn = gmail["connections"][0]
    assert (conn["status"], conn["health"], gmail["connected"]) == ("active", "ok", True)
    assert conn["connected_at"] is not None
    assert list(composio.triggers.values()) == [("GMAIL_NEW_GMAIL_MESSAGE", account_id)]
    # A second sync doesn't create a second trigger.
    await client.post(f"{URL}/gmail/sync", headers=h)
    assert len(composio.triggers) == 1
    assert "composio_account_id" not in conn  # never exposed

    r = await client.delete(f"{URL}/gmail", headers=h)
    assert r.status_code == 204
    gmail = next(
        p
        for p in (await client.get(URL, headers=h)).json()["providers"]
        if p["provider"] == "gmail"
    )
    assert gmail["connections"][0]["status"] == "disconnected"
    assert gmail["connected"] is False
    async with tenant_session(ctx_of(ws), ws.sessions) as s:
        (item,) = (await s.execute(select(OutboxItem))).scalars().all()
    assert item.kind == "integration.disconnect"
    assert item.payload["account_id"] == account_id
    assert item.idempotency_key == f"integration.disconnect:{conn['id']}"
    # Revocation happens through the outbox dispatcher, not inline.
    assert composio.deleted == []
    # Disconnecting again is a no-op.
    assert (await client.delete(f"{URL}/gmail", headers=h)).status_code == 204


async def test_whatsapp_has_no_trigger_yet(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    await client.post(f"{URL}/whatsapp/connect", headers=ws.headers())
    (account_id,) = composio.accounts
    composio.activate(account_id)
    r = await client.post(f"{URL}/whatsapp/sync", headers=ws.headers())
    wa = next(p for p in r.json()["providers"] if p["provider"] == "whatsapp")
    assert wa["connections"][0]["status"] == "active"
    assert composio.triggers == {}


async def test_revoked_account_turns_the_connection_to_error(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    await client.post(f"{URL}/gmail/connect", headers=ws.headers())
    (account_id,) = composio.accounts
    composio.accounts[account_id] = composio.accounts[account_id].model_copy(
        update={"status": "REVOKED"}
    )
    r = await client.post(f"{URL}/gmail/sync", headers=ws.headers())
    conn = next(p for p in r.json()["providers"] if p["provider"] == "gmail")["connections"][0]
    assert (conn["status"], conn["health"], conn["error_count"]) == ("error", "failing", 1)
    assert "Reconnect" in conn["last_error"]


async def test_unconfigured_provider_is_400(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    r = await client.post(f"{URL}/outlook/connect", headers=ws.headers())
    assert r.status_code == 400


async def test_unknown_provider_is_422(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    assert (await client.post(f"{URL}/telegram/connect", headers=ws.headers())).status_code == 422


async def test_composio_down_is_503(
    client: httpx.AsyncClient,
    ws: Workspace,
    composio: FakeComposioClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(**_: object) -> None:
        raise ComposioUnavailableError("timeout")

    monkeypatch.setattr(composio, "create_connect_link", down)
    r = await client.post(f"{URL}/gmail/connect", headers=ws.headers())
    assert r.status_code == 503
    assert (await client.get(URL, headers=ws.headers())).json()["providers"][0]["connections"] == []


async def test_permissions(
    client: httpx.AsyncClient, ws: Workspace, composio: FakeComposioClient
) -> None:
    ops = await ws.add_member(Role.OPS)
    assert (await client.get(URL, headers=ops)).status_code == 200
    assert (await client.post(f"{URL}/gmail/connect", headers=ops)).status_code == 403
    assert (await client.post(f"{URL}/gmail/sync", headers=ops)).status_code == 403
    assert (await client.delete(f"{URL}/gmail", headers=ops)).status_code == 403
    admin = await ws.add_member(Role.ADMIN)
    assert (await client.post(f"{URL}/gmail/connect", headers=admin)).status_code == 201


async def test_connections_are_per_tenant(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, composio: FakeComposioClient
) -> None:
    await client.post(f"{URL}/gmail/connect", headers=ws.headers())
    other = (await client.get(URL, headers=other_ws.headers())).json()
    assert all(p["connections"] == [] for p in other["providers"])
    assert (await client.delete(f"{URL}/gmail", headers=other_ws.headers())).status_code == 204
    mine = (await client.get(URL, headers=ws.headers())).json()
    gmail = next(p for p in mine["providers"] if p["provider"] == "gmail")
    assert gmail["connections"][0]["status"] == "pending"
