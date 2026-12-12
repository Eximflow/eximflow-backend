"""AG2 wave base (#64, ADR 0456) on the real database: the six new AI switches through the
switches API (listing, turning off, shadow, permissions) and the four desk automation keys through
the automations API (policies, refusals, readiness)."""

from __future__ import annotations

from typing import Any

import httpx

from app.core import copy
from app.core.ai_features import PLATFORM_ONLY_FEATURES, AIFeature
from app.core.approval_constants import AUTOMATION_ACTIONS, AutomationKey, RecipientClass
from app.core.constants import Role
from tests.integration.conftest import Workspace

FEATURES = "/api/v1/ai/features"
AUTOMATIONS = "/api/v1/automations"
DESKS = ("documentation_desk", "logistics_desk", "collections_desk", "sales_desk")
HELPERS = ("form_drafts", "report_questions")
NEW = (*DESKS, *HELPERS)
DESK_MANUAL = "Work from the Next steps list on the record and take each action yourself."


def feature(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(f for f in body["features"] if f["key"] == key)


async def test_ac1_six_new_switches_listed(client: httpx.AsyncClient, ws: Workspace) -> None:
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.get(FEATURES, headers=viewer)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["features"]) == len(AIFeature) - len(PLATFORM_ONLY_FEATURES)  # #169
    for key in NEW:
        f = feature(body, key)
        for part in ("name", "description", "manual"):
            assert f[part], (key, part)
        for text in (f["name"], f["description"], f["manual"]):
            assert "agent" not in text.lower()
        assert f["enabled"] is True
        # No desk shadow runs exist yet (ADR 0456): none of the six can run in shadow.
        assert f["shadow_supported"] is False, key
    assert feature(body, "sales_desk")["name"] == "Sales desk"
    assert feature(body, "logistics_desk")["manual"] == DESK_MANUAL
    assert feature(body, "form_drafts")["name"] == "Draft with AI"
    assert feature(body, "form_drafts")["manual"] == "Fill in the form by hand."
    assert feature(body, "report_questions")["manual"] == (
        "Open the report and set its filters yourself."
    )


async def test_ac2_set_shadow_and_permission(client: httpx.AsyncClient, ws: Workspace) -> None:
    admin = await ws.add_member(Role.ADMIN)
    for key in NEW:
        r = await client.put(f"{FEATURES}/{key}", json={"enabled": False}, headers=admin)
        assert r.status_code == 200, r.text
        f = feature(r.json(), key)
        assert f["enabled"] is False
        assert f["reason"] == "feature_off_for_workspace"
    # Turning the new switches off leaves the existing ones on.
    assert feature(r.json(), "purser")["enabled"] is True

    for key in NEW:
        refused = await client.put(f"{FEATURES}/{key}", json={"mode": "shadow"}, headers=admin)
        assert refused.status_code == 409, refused.text
        assert refused.json()["details"]["code"] == "ai_shadow_unsupported"
        assert refused.json()["details"]["feature"] == key

    for role in (Role.VIEWER, Role.OPS, Role.FINANCE):
        headers = await ws.add_member(role)
        for key in ("report_questions", "sales_desk"):
            r = await client.put(f"{FEATURES}/{key}", json={"enabled": True}, headers=headers)
            assert r.status_code == 403, (role, key)


async def test_ac4_desk_automation_policies(client: httpx.AsyncClient, ws: Workspace) -> None:
    def policy(action: str) -> dict[str, str]:
        return {"action_type": action, "recipient_class": "customer", "level": "always_ask"}

    r = await client.put(
        f"{AUTOMATIONS}/sales_desk/policy", json=policy("send_message"), headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    r = await client.put(
        f"{AUTOMATIONS}/collections_desk/policy",
        json=policy("send_payment_reminder"),
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text

    for key, action in (("sales_desk", "move_money"), ("collections_desk", "select_freight_quote")):
        r = await client.put(
            f"{AUTOMATIONS}/{key}/policy", json=policy(action), headers=ws.headers()
        )
        assert r.status_code == 400, (key, action, r.text)
        # The existing `action_not_in_automation` refusal: it names the automation (no code).
        assert r.json()["detail"] == copy.APPROVAL_ERRORS["action_not_in_automation"].format(
            automation=copy.AUTOMATION_NAMES[key]
        )

    for key in DESKS:
        r = await client.get(f"{AUTOMATIONS}/{key}/readiness", headers=ws.headers())
        assert r.status_code == 200, (key, r.text)
        rows = r.json()["rows"]
        assert len(rows) == len(AUTOMATION_ACTIONS[AutomationKey(key)]) * len(RecipientClass)
