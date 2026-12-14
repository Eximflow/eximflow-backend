"""Onboarding progress over HTTP (ONB-01..07, ADR 0119 §2): steps follow the workspace's records,
skips and confirmations are stored, permissions, isolation."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.constants import Role
from tests.access_support import GSTIN
from tests.integration.access.conftest import API, add_member
from tests.integration.access.test_bank_accounts import company_account
from tests.integration.conftest import Workspace, WorkspaceFactory

ONB = f"{API}/onboarding"
ADDRESS = {"line1": "1 Synthetic Road", "city": "Mumbai", "postal_code": "400001", "country": "IN"}

pytestmark = pytest.mark.asyncio


def states(body: dict[str, Any]) -> dict[str, str]:
    return {s["key"]: s["state"] for s in body["steps"]}


async def progress(client: httpx.AsyncClient, ws: Workspace) -> dict[str, Any]:
    r = await client.get(ONB, headers=ws.headers())
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_new_workspace_starts_with_the_company_step(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    body = await progress(client, ws)
    assert [s["key"] for s in body["steps"]] == [
        "company", "registrations", "bank", "team", "data_import", "channels", "trade_lanes"
    ]  # fmt: skip
    assert set(states(body).values()) == {"pending"}
    assert body["next_step"] == "company"
    assert (body["done"], body["skipped"], body["total"], body["finished"]) == (0, 0, 7, False)
    company = body["steps"][0]
    # Provisioned with a country and currency; legal name and address are still missing.
    assert [m["code"] for m in company["missing"]] == ["company.legal_name", "company.address"]
    assert company["required"] is True
    assert company["screen"] == "ONB-01"


async def test_steps_turn_done_as_the_records_appear(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    h = ws.headers()
    r = await client.post(f"{ONB}/steps/company/complete", headers=h)
    assert r.status_code == 409
    assert r.json()["details"] == {
        "code": "onboarding_step_incomplete",
        "step": "company",
        "missing": ["company.legal_name", "company.address"],
    }
    r = await client.patch(
        f"{API}/workspace",
        json={"legal_name": "Synthetic Exports Pvt Ltd", "registered_address": ADDRESS},
        headers=h,
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"{API}/registrations", json={"type_code": "GSTIN", "number": GSTIN}, headers=h
    )
    assert r.status_code == 201, r.text
    r = await client.post(f"{API}/bank-accounts", json=company_account(), headers=h)
    assert r.status_code == 201, r.text
    r = await client.post(
        f"{API}/workspace/invitations",
        json={"email": f"colleague-{uuid.uuid4().hex[:6]}@example.test", "role": "operations"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    r = await client.post(
        f"{API}/parties",
        json={"legal_name": "Rhein Synthetic GmbH", "roles": ["customer"], "country": "DE"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    body = await progress(client, ws)
    assert states(body)["data_import"] == "pending"  # parties alone aren't enough
    r = await client.post(
        f"{API}/products",
        json={"sku": f"SYN-{uuid.uuid4().hex[:6]}", "name": "Synthetic resin", "unit": "KGM"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    r = await client.post(f"{API}/rule-packs/install-starter", headers=h)
    assert r.status_code == 200, r.text

    body = await progress(client, ws)
    assert states(body) == {
        "company": "done",
        "registrations": "done",
        "bank": "done",
        "team": "done",
        "data_import": "done",
        "channels": "pending",
        "trade_lanes": "done",
    }
    assert body["next_step"] == "channels"
    by = {s["key"]: s for s in body["steps"]}
    assert by["registrations"]["counts"] == {"registrations": 1}
    assert by["team"]["counts"]["invitations"] == 1
    assert by["trade_lanes"]["counts"]["rule_packs"] >= 1

    # Confirming a done step records who and when; the same answer twice changes nothing.
    r = await client.post(f"{ONB}/steps/company/complete", headers=h)
    assert r.status_code == 200
    company = r.json()["steps"][0]
    assert company["mark"] == "completed"
    assert company["marked_by"] == str(ws.owner_id)
    again = await client.post(f"{ONB}/steps/company/complete", headers=h)
    assert again.json()["steps"][0]["marked_at"] == company["marked_at"]

    # Channels are optional: skipping finishes onboarding.
    r = await client.post(f"{ONB}/steps/channels/skip", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert states(body)["channels"] == "skipped"
    assert body["finished"] is True
    assert body["next_step"] is None
    assert (body["done"], body["skipped"]) == (6, 1)


async def test_company_step_cannot_be_skipped(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await client.post(f"{ONB}/steps/company/skip", headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "onboarding_step_required"


async def test_complete_after_skip_needs_the_data(client: httpx.AsyncClient, ws: Workspace) -> None:
    h = ws.headers()
    assert (await client.post(f"{ONB}/steps/bank/skip", headers=h)).status_code == 200
    r = await client.post(f"{ONB}/steps/bank/complete", headers=h)
    assert r.status_code == 409
    assert r.json()["details"]["missing"] == ["bank"]
    await client.post(f"{API}/bank-accounts", json=company_account(), headers=h)
    r = await client.post(f"{ONB}/steps/bank/complete", headers=h)
    assert r.status_code == 200
    bank = next(s for s in r.json()["steps"] if s["key"] == "bank")
    assert (bank["state"], bank["mark"]) == ("done", "completed")


async def test_marks_are_audited_and_emit_events(
    client: httpx.AsyncClient, ws: Workspace, owner_engine: AsyncEngine
) -> None:
    await client.post(f"{ONB}/steps/team/skip", headers=ws.headers())
    async with owner_engine.connect() as conn:
        await conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ws.tenant_id)}
        )
        audit = (
            (
                await conn.execute(
                    text("SELECT summary FROM audit_log WHERE summary LIKE 'Onboarding step%'")
                )
            )
            .scalars()
            .all()
        )
        events = (
            (
                await conn.execute(
                    text("SELECT payload FROM domain_events WHERE type = 'onboarding.step_skipped'")
                )
            )
            .scalars()
            .all()
        )
    assert audit == ["Onboarding step skipped: Team"]
    assert events == [{"step": "team", "label": "Team"}]
    feed = (await client.get(f"{API}/activity", headers=ws.headers())).json()
    assert any("Onboarding: Team skipped" in str(item) for item in feed["items"])


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATIONS, Role.FINANCE])
async def test_only_owners_and_admins_mark_steps(
    client: httpx.AsyncClient, ws: Workspace, role: Role
) -> None:
    member = await add_member(client, ws, role)
    assert (await client.get(ONB, headers=member.headers)).status_code == 200
    r = await client.post(f"{ONB}/steps/channels/skip", headers=member.headers)
    assert r.status_code == 403


async def test_admins_mark_steps(client: httpx.AsyncClient, ws: Workspace) -> None:
    admin = await add_member(client, ws, Role.ADMIN)
    r = await client.post(f"{ONB}/steps/channels/skip", headers=admin.headers)
    assert r.status_code == 200


async def test_unknown_step_is_422_and_no_token_is_401(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await client.post(f"{ONB}/steps/billing/skip", headers=ws.headers())
    assert r.status_code == 422
    assert (await client.get(ONB)).status_code == 401


async def test_progress_is_per_workspace(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    await client.post(f"{ONB}/steps/channels/skip", headers=ws.headers())
    await client.post(
        f"{API}/parties",
        json={"legal_name": "Isolated Synthetic", "roles": ["customer"], "country": "IN"},
        headers=ws.headers(),
    )
    other = await progress(client, other_ws)
    assert states(other)["channels"] == "pending"
    assert all(s["mark"] is None for s in other["steps"])


async def test_recover_first_signup_country_in_place(
    client: httpx.AsyncClient, make_workspace: WorkspaceFactory
) -> None:
    """Clerk can provision a company before the owner chooses the workspace country."""
    ws = await make_workspace(country="ZZ", currency="XXX")
    h = ws.headers()
    profile = await client.patch(
        f"{API}/workspace",
        json={
            "legal_name": "Synthetic Exports Pvt Ltd",
            "registered_address": ADDRESS,
            "base_currency": "INR",
        },
        headers=h,
    )
    assert profile.status_code == 200, profile.text
    bank = await client.post(f"{API}/bank-accounts", json=company_account(), headers=h)
    assert bank.status_code == 201, bank.text
    party = await client.post(
        f"{API}/parties",
        json={"legal_name": "Rhein Synthetic GmbH", "roles": ["customer"], "country": "DE"},
        headers=h,
    )
    assert party.status_code == 201, party.text
    before = await progress(client, ws)
    assert [m["code"] for m in before["steps"][0]["missing"]] == ["company.country"]

    repaired = await client.patch(f"{API}/workspace", json={"country": "IN"}, headers=h)
    assert repaired.status_code == 200, repaired.text
    saved = (await client.get(f"{API}/workspace", headers=h)).json()
    assert saved["id"] == str(ws.tenant_id)
    assert saved["country"] == saved["registered_address"]["country"] == "IN"
    assert saved["base_currency"] == "INR"
    assert states(await progress(client, ws))["company"] == "done"
    for resource, record in (("bank-accounts", bank), ("parties", party)):
        record_id = record.json()["id"]
        fetched = await client.get(f"{API}/{resource}/{record_id}", headers=h)
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["id"] == record_id
    registration = await client.post(
        f"{API}/registrations", json={"type_code": "GSTIN", "number": GSTIN}, headers=h
    )
    assert registration.status_code == 201, registration.text
    complete = await client.post(f"{ONB}/steps/company/complete", headers=h)
    assert complete.status_code == 200, complete.text
