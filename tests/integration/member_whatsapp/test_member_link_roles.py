"""AC1 (#659): every member, whatever their role, links a phone to the EximFlow WhatsApp number
exactly as the owner does (#124's routes have no role check); one live link per member."""

from __future__ import annotations

import httpx
import pytest

from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.member_whatsapp.support import global_rows, link

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_feature_enabled")]


async def test_ac1_every_role_can_link(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    for role in (Role.VIEWER, Role.SALES, Role.FINANCE):
        headers = await ws.add_member(role)
        # 202 with the code sent through the outbox, then 200 `verified = true` (inside `link`).
        number, user_id = await link(client, ws, owner_whatsapp, headers)
        listed = (await client.get("/api/v1/me/channels", headers=headers)).json()
        assert [c["verified"] for c in listed] == [True], role
        assert listed[0]["address_masked"].endswith(number[-4:])
        # A second number replaces the first: still one live link for the member.
        await link(client, ws, owner_whatsapp, headers)
        live = await global_rows(
            ws,
            "SELECT count(*) FROM user_channels WHERE user_id = :u AND revoked_at IS NULL",
            u=user_id,
        )
        assert live == [(1,)], role
