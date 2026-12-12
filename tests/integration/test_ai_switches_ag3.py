"""AG3 wave base (#108, ADR 0463) on the real database: the `voice_notes` and `translation` AI
switches through the switches API (listing, turning off, shadow refused, permissions)."""

from __future__ import annotations

from typing import Any

import httpx

from app.core.ai_features import PLATFORM_ONLY_FEATURES, AIFeature
from app.core.constants import Role
from tests.integration.conftest import Workspace

FEATURES = "/api/v1/ai/features"
NEW = ("voice_notes", "translation")
# The fields of the ticket's example entry (§7).
EXAMPLE = ("key", "name", "description", "manual", "enabled", "reason", "shadow_supported")


def feature(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(f for f in body["features"] if f["key"] == key)


async def test_ac1_switches_listed_and_shadow_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.get(FEATURES, headers=viewer)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["features"]) == len(AIFeature) - len(PLATFORM_ONLY_FEATURES)  # #169
    for key in NEW:
        f = feature(body, key)
        for part in ("name", "description", "manual"):
            assert f[part], (key, part)
            assert "agent" not in f[part].lower(), (key, part)
        assert f["enabled"] is True
        assert f["reason"] == "on"
        # #127 added the voice-notes shadow run; translation's comes with #131.
        assert f["shadow_supported"] is (key == "voice_notes"), key
    voice = feature(body, "voice_notes")
    assert {k: voice[k] for k in EXAMPLE} == {
        "key": "voice_notes",
        "name": "Voice notes",
        "description": (
            "Turns voice notes into text and suggests tasks, notes and replies for you to confirm."
        ),
        "manual": "Type the note yourself.",
        "enabled": True,
        "reason": "on",
        "shadow_supported": True,
    }
    assert feature(body, "translation")["manual"] == (
        "Use a message template written in their language, or write the message yourself."
    )

    admin = await ws.add_member(Role.ADMIN)
    for key in NEW:
        r = await client.put(f"{FEATURES}/{key}", json={"enabled": False}, headers=admin)
        assert r.status_code == 200, r.text
        f = feature(r.json(), key)
        assert f["enabled"] is False
        assert f["reason"] == "feature_off_for_workspace"
        # Turning a new switch off leaves the existing ones on.
        assert feature(r.json(), "purser")["enabled"] is True

    for key in ("translation",):  # voice_notes supports shadow since #127
        refused = await client.put(f"{FEATURES}/{key}", json={"mode": "shadow"}, headers=admin)
        assert refused.status_code == 409, refused.text
        assert refused.json()["details"]["code"] == "ai_shadow_unsupported"
        assert refused.json()["details"]["feature"] == key


async def test_ac4_permission(client: httpx.AsyncClient, ws: Workspace) -> None:
    for role in (Role.VIEWER, Role.OPS, Role.FINANCE):
        headers = await ws.add_member(role)
        for key in NEW:
            r = await client.put(f"{FEATURES}/{key}", json={"enabled": True}, headers=headers)
            assert r.status_code == 403, (role, key, r.text)
