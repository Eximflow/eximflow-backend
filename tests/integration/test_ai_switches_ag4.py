"""AG4 wave base (#138, ADR 0268) on the real database: the `external_agents` switch through the
switches API (listed, off for the deployment by default, on with its flag, shadow refused,
permissions)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from app.core.ai_features import PLATFORM_ONLY_FEATURES, AIFeature
from app.core.config import get_settings
from app.core.constants import Role
from tests.integration.conftest import Workspace

FEATURES = "/api/v1/ai/features"
KEY = "external_agents"
# The ticket's example entry (§7), with the deployment default.
EXAMPLE = {
    "key": KEY,
    "name": "Connected AI systems",
    "description": (
        "Lets your own AI tools and your trading partners' AI systems read and draft work in "
        "EximFlow. Everything they draft waits in Approvals."
    ),
    "manual": "Use the web app, or email or WhatsApp the same party.",
    "enabled": False,
    "reason": "feature_off_for_deployment",
    "shadow_supported": False,
}


def feature(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(f for f in body["features"] if f["key"] == key)


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Set deployment switches (env) for one test."""

    def set_env(**env: str) -> None:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        get_settings.cache_clear()

    yield set_env
    monkeypatch.undo()
    get_settings.cache_clear()


async def test_ac4_listed_and_shadow_refused(
    client: httpx.AsyncClient, ws: Workspace, deployment: Callable[..., None]
) -> None:
    deployment(AI_EXTERNAL_AGENTS_ENABLED="false")
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.get(FEATURES, headers=viewer)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["features"]) == len(AIFeature) - len(PLATFORM_ONLY_FEATURES)  # #169
    f = feature(body, KEY)
    assert {k: f[k] for k in EXAMPLE} == EXAMPLE
    for part in ("name", "description", "manual"):
        assert "agent" not in f[part].lower(), part
    assert f["can_enable"] is False
    # The other switches are untouched.
    assert feature(body, "purser")["enabled"] is True

    admin = await ws.add_member(Role.ADMIN)
    # A workspace can't turn it on beyond the deployment.
    r = await client.put(f"{FEATURES}/{KEY}", json={"enabled": True}, headers=admin)
    assert r.status_code == 409, r.text
    assert r.json()["details"] == {
        "code": "ai_feature_unavailable",
        "feature": KEY,
        "reason": "feature_off_for_deployment",
    }
    assert "agent" not in r.json()["detail"].lower()

    deployment(AI_EXTERNAL_AGENTS_ENABLED="true")
    r = await client.get(FEATURES, headers=viewer)
    assert r.status_code == 200, r.text
    f = feature(r.json(), KEY)
    assert (f["enabled"], f["reason"]) == (True, "on")

    refused = await client.put(f"{FEATURES}/{KEY}", json={"mode": "shadow"}, headers=admin)
    assert refused.status_code == 409, refused.text
    assert refused.json()["details"]["code"] == "ai_shadow_unsupported"
    assert refused.json()["details"]["feature"] == KEY

    r = await client.put(f"{FEATURES}/{KEY}", json={"enabled": False}, headers=admin)
    assert r.status_code == 200, r.text
    assert feature(r.json(), KEY)["reason"] == "feature_off_for_workspace"


async def test_ac4_permission(client: httpx.AsyncClient, ws: Workspace) -> None:
    for role in (Role.VIEWER, Role.OPS, Role.FINANCE):
        headers = await ws.add_member(role)
        for body in ({"enabled": True}, {"mode": "on"}):
            r = await client.put(f"{FEATURES}/{KEY}", json=body, headers=headers)
            assert r.status_code == 403, (role, body, r.text)
