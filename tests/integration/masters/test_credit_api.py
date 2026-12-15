"""Credit limits, exposure and the credit check at order confirmation (ADR 0132)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.masters.support import (
    API,
    SO,
    acetone,
    customer,
    dubai_entity,
    member_headers,
    ok,
    problem,
    sales_order,
    transition,
    with_etag,
)
from tests.integration.payments.support import live_lut
from tests.integration.sales.support import set_limits


@pytest.fixture
async def lut(ws: Workspace) -> None:
    """A live LUT for a test that issues an invoice without the payments helpers (#60)."""
    await live_lut(ws)


def _limits(party_id: str) -> str:
    return f"{API}/parties/{party_id}/credit-limits"


async def _rate(client: httpx.AsyncClient, ws: Workspace, rate: str = "80.0000") -> None:
    body = {
        "base": "USD",
        "quote": "INR",
        "rate": rate,
        "rate_date": clock.now().date().isoformat(),
    }
    await ok(await client.post(f"{API}/fx-rates", json=body, headers=ws.headers()), 201)


async def _limit(
    client: httpx.AsyncClient, ws: Workspace, party_id: str, amount: str = "1000", **kw: Any
) -> dict[str, Any]:
    body = {"source": "internal", "amount": amount, "currency": "USD", **kw}
    return await ok(await client.post(_limits(party_id), json=body, headers=ws.headers()), 201)


async def _confirmed(
    client: httpx.AsyncClient, ws: Workspace, buyer: str, product: str, qty: str, price: str
) -> dict[str, Any]:
    so = await sales_order(client, ws, buyer, product, qty=qty, price=price)
    return await ok(await transition(client, ws, f"{SO}/{so['id']}", "confirmed"))


async def test_credit_limits_crud_with_overlap_if_match_and_roles(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    buyer = await customer(client, ws)
    finance, _ = await member_headers(client, ws, Role.FINANCE)
    sales, _ = await member_headers(client, ws, Role.SALES)
    viewer, _ = await member_headers(client, ws, Role.VIEWER)
    key = {"Idempotency-Key": f"cl-{uuid.uuid4()}"}
    body = {
        "amount": "50000",
        "currency": "usd",
        "valid_from": "2026-01-01",
        "valid_to": "2026-12-31",
    }
    first = await ok(await client.post(_limits(buyer), json=body, headers={**finance, **key}), 201)
    assert first["state"] == "active"
    assert first["source_label"] == "Internal"
    again = await ok(await client.post(_limits(buyer), json=body, headers={**finance, **key}), 201)
    assert again["id"] == first["id"]
    problem(
        await client.post(
            _limits(buyer), json={**body, "valid_from": "2026-06-01"}, headers=finance
        ),
        409,
        "credit_limit_overlap",
    )
    insurer = await ok(
        await client.post(
            _limits(buyer),
            json={
                "source": "credit_insurer",
                "insurer_name": "Synthetic Credit Insurance",
                "policy_reference": "POL-1",
                "amount": "30000",
                "currency": "USD",
            },
            headers=finance,
        ),
        201,
    )
    problem(
        await client.post(
            _limits(buyer),
            json={"source": "credit_insurer", "amount": "1", "currency": "USD"},
            headers=finance,
        ),
        422,
    )
    assert (await client.post(_limits(buyer), json=body, headers=sales)).status_code == 403
    assert (await client.get(_limits(buyer), headers=viewer)).status_code == 403
    response = await client.get(_limits(buyer), headers=sales)
    assert response.status_code == 200
    listed = response.json()
    assert isinstance(listed, list)
    assert {x["id"] for x in listed} == {first["id"], insurer["id"]}
    url = f"{_limits(buyer)}/{first['id']}"
    assert (await client.patch(url, json={"amount": "1"}, headers=finance)).status_code == 428
    assert (
        await client.patch(url, json={"amount": "1"}, headers=with_etag(finance, 9))
    ).status_code == 412
    edited = await ok(
        await client.patch(url, json={"amount": "60000.50"}, headers=with_etag(finance, 1))
    )
    assert edited["amount"] == "60000.5000"
    assert (await client.delete(url, headers=with_etag(finance, 2))).status_code == 204
    problem(
        await client.patch(url, json={"amount": "1"}, headers=with_etag(finance, 3)),
        409,
        "subject_archived",
    )
    history = await ok(
        await client.get(
            f"{API}/audit",
            params={"subject_type": "party", "subject_id": buyer},
            headers=ws.headers(),
        )
    )
    assert any("Credit limit" in e["summary"] for e in history["items"])
    assert (await client.get(f"{_limits(str(uuid.uuid4()))}", headers=finance)).status_code == 404


@pytest.mark.usefixtures("lut")
async def test_exposure_counts_each_amount_once_in_base_currency(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    buyer, acet = await customer(client, ws), await acetone(client, ws)
    so = await _confirmed(client, ws, buyer, acet, "1000", "1.0000")
    # 400 USD invoiced (open).
    await ok(
        await client.post(
            f"{API}/invoices",
            json={"sales_order_id": so["id"], "amount": "400.00"},
            headers=ws.headers(),
        ),
        201,
    )
    # A shipment that sailed with 300 USD of cargo and no invoice yet.
    await ok(
        await client.patch(
            f"{SO}/{so['id']}",
            json={"payment_method": "advance"},
            headers=with_etag(ws.headers(), so["version"]),
        )
    )
    shipment = await ok(
        await client.post(
            f"{SO}/{so['id']}/shipments", json={"destination_country": "DE"}, headers=ws.headers()
        ),
        201,
    )
    async with tenant_session(
        TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM), ws.sessions
    ) as s:
        await s.execute(
            text(
                "UPDATE shipments SET ops_state = 'sailed', value_amount = 300, "
                "value_currency = 'USD' WHERE id = :id"
            ),
            {"id": shipment["id"]},
        )
    await _limit(client, ws, buyer, "1500")
    unknown = await ok(await client.get(f"{API}/parties/{buyer}/exposure", headers=ws.headers()))
    assert unknown["status"] == "unknown"
    assert unknown["unconverted"]
    await _rate(client, ws)
    exposure = await ok(await client.get(f"{API}/parties/{buyer}/exposure", headers=ws.headers()))
    assert exposure["base_currency"] == "INR"
    assert exposure["unpaid_invoices"] == [
        {"currency": "USD", "amount": "400.0000", "count": 1, "base_amount": "32000.0000"}
    ]
    assert exposure["shipped_not_invoiced"][0]["amount"] == "300.0000"
    # The order's remaining 300 USD: 1,000 less what is invoiced and shipped-not-invoiced.
    assert exposure["open_orders"][0]["amount"] == "300.0000"
    assert exposure["total"] == "80000.0000"
    assert exposure["status"] == "within_limit"
    assert exposure["headroom"] == "40000.0000"
    assert exposure["limits"][0]["utilisation_pct"] == "66.6700"


async def test_confirming_over_the_limit_waits_for_a_second_persons_credit_approval(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _rate(client, ws)
    buyer, acet = await customer(client, ws), await acetone(client, ws)
    await _limit(client, ws, buyer, "1000")
    await _confirmed(client, ws, buyer, acet, "800", "1.0000")
    seller, _ = await member_headers(client, ws, Role.SALES)
    approver, approver_member = await member_headers(client, ws, Role.SALES)
    so = await sales_order(client, ws, buyer, acet, qty="500", price="1.0000", headers=seller)
    url = f"{SO}/{so['id']}"
    held = await transition(client, ws, url, "confirmed", headers=seller)
    assert held.status_code == 202, held.text
    body = held.json()
    assert body["status"] == "draft"
    hold = body["credit_hold"]
    assert (hold["status"], hold["reason"], hold["currency"]) == ("pending", "over_limit", "INR")
    assert hold["exposure_amount"] == "104000.0000"
    assert hold["limit_amount"] == "80000.0000"
    assert hold["over_by"] == "24000.0000"
    # Asking again refreshes the same hold.
    again = await transition(client, ws, url, "confirmed", headers=seller)
    assert again.status_code == 202
    assert again.json()["credit_hold"]["id"] == hold["id"]
    # Approvers are told.
    notes = await ok(await client.get(f"{API}/notifications", headers=approver))
    assert any(n["subject_id"] == so["id"] for n in notes["items"])
    decide = f"{url}/credit-approval"
    problem(
        await client.post(decide, json={"decision": "approve"}, headers=seller), 403, "credit_self"
    )
    problem(
        await client.post(decide, json={"decision": "approve"}, headers=approver),
        403,
        "no_approval_limit",
    )
    await ok(
        await client.patch(
            f"{API}/workspace/members/{approver_member}",
            json={"approval_limit_amount": "100", "approval_limit_currency": "USD"},
            headers=ws.headers(),
        )
    )
    problem(
        await client.post(decide, json={"decision": "approve"}, headers=approver),
        403,
        "above_approval_limit",
    )
    await set_limits(
        client,
        ws,
        floor=None,
        role_limits=[{"role": "sales", "amount": "10000", "currency": "USD"}],
    )
    await ok(
        await client.patch(
            f"{API}/workspace/members/{approver_member}",
            json={"approval_limit_amount": None, "approval_limit_currency": None},
            headers=ws.headers(),
        )
    )
    approved = await ok(
        await client.post(
            decide,
            json={"decision": "approve", "note": "Buyer paid the last invoice"},
            headers=approver,
        )
    )
    assert approved["status"] == "confirmed"
    assert approved["credit_hold"]["status"] == "approved"
    assert approved["credit_hold"]["decision_note"] == "Buyer paid the last invoice"
    problem(
        await client.post(decide, json={"decision": "approve"}, headers=ws.headers()),
        409,
        "credit_not_requested",
    )


async def test_refused_credit_leaves_the_order_unconfirmed(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _rate(client, ws)
    buyer, acet = await customer(client, ws), await acetone(client, ws)
    await _limit(client, ws, buyer, "100")
    so = await sales_order(client, ws, buyer, acet, qty="500", price="1.0000")
    url = f"{SO}/{so['id']}"
    assert (await transition(client, ws, url, "confirmed")).status_code == 202
    finance, _ = await member_headers(client, ws, Role.FINANCE)
    viewer, _ = await member_headers(client, ws, Role.VIEWER)
    hidden = await ok(await client.get(url, headers=viewer))
    assert hidden["credit_hold"]["amounts_visible"] is False
    assert hidden["credit_hold"]["exposure_amount"] is None
    assert (await client.get(f"{API}/parties/{buyer}/exposure", headers=viewer)).status_code == 403
    problem(
        await client.post(f"{url}/credit-approval", json={"decision": "approve"}, headers=viewer),
        403,
    )
    refused = await ok(
        await client.post(
            f"{url}/credit-approval",
            json={"decision": "reject", "note": "Overdue"},
            headers=ws.headers(),
        )
    )
    assert refused["status"] == "draft"
    assert refused["credit_hold"]["status"] == "rejected"
    shown = await ok(await client.get(url, headers=finance))
    assert shown["credit_hold"]["amounts_visible"] is True
    # Asking again opens a new hold.
    retry = await transition(client, ws, url, "confirmed")
    assert retry.status_code == 202
    assert retry.json()["credit_hold"]["id"] != refused["credit_hold"]["id"]


async def test_orders_without_a_limit_or_to_our_own_entities_confirm_directly(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    acet = await acetone(client, ws)
    free = await _confirmed(client, ws, await customer(client, ws), acet, "100000", "9.0000")
    assert free["status"] == "confirmed"
    assert free["credit_hold"] is None
    dxb = await dubai_entity(client, ws)
    await _limit(client, ws, dxb["party_id"], "1")
    internal = await _confirmed(client, ws, dxb["party_id"], acet, "100", "1.0000")
    assert internal["status"] == "confirmed"


async def test_the_older_party_limit_field_counts_until_limits_are_recorded(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    buyer = await ok(
        await client.post(
            f"{API}/parties",
            json={
                "legal_name": f"Legacy Limit Buyer {uuid.uuid4().hex[:5]}",
                "roles": ["customer"],
                "country": "DE",
                "credit_limit_amount": "10",
                "credit_limit_currency": "USD",
            },
            headers=ws.headers(),
        ),
        201,
    )
    await _rate(client, ws)
    acet = await acetone(client, ws)
    so = await sales_order(client, ws, buyer["id"], acet, qty="100", price="1.0000")
    held = await transition(client, ws, f"{SO}/{so['id']}", "confirmed")
    assert held.status_code == 202
    assert held.json()["credit_hold"]["limit_id"] is None
    # A recorded limit replaces the field.
    await _limit(client, ws, buyer["id"], "100000")
    exposure = await ok(
        await client.get(f"{API}/parties/{buyer['id']}/exposure", headers=ws.headers())
    )
    assert [lim["amount"] for lim in exposure["limits"]] == ["100000.0000"]


async def test_missing_fx_hold_expires_when_confirmation_recheck_passes(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _rate(client, ws)
    buyer, acet = await customer(client, ws), await acetone(client, ws)
    await _limit(client, ws, buyer, "100000", currency="EUR")
    so = await sales_order(client, ws, buyer, acet, qty="20000", price="1.4900")
    url = f"{SO}/{so['id']}"
    held = await transition(client, ws, url, "confirmed")
    assert held.status_code == 202
    assert held.json()["credit_hold"]["reason"] == "fx_rate_missing"
    await ok(
        await client.post(
            f"{API}/fx-rates",
            json={
                "base": "EUR",
                "quote": "INR",
                "rate": "90.00",
                "rate_date": clock.now().date().isoformat(),
            },
            headers=ws.headers(),
        ),
        201,
    )
    confirmed = await ok(await transition(client, ws, url, "confirmed"))
    reloaded = await ok(await client.get(url, headers=ws.headers()))
    for detail in (confirmed, reloaded):
        assert detail["status"] == "confirmed"
        assert detail["credit_hold"] is None


@pytest.mark.parametrize(
    ("amount", "status", "headroom"),
    [("209999.99", "over_limit", "-0.0100"), ("210000", "within_limit", "0.0000")],
)
async def test_credit_projection_uses_confirmation_fx_without_mutating_draft(
    client: httpx.AsyncClient, ws: Workspace, amount: str, status: str, headroom: str
) -> None:
    buyer, product = await customer(client, ws), await acetone(client, ws)
    await _limit(client, ws, buyer, amount, currency="INR")
    so = await sales_order(client, ws, buyer, product, qty="1000", price="2.5000")
    url = f"{API}/parties/{buyer}/exposure"
    projected = f"{url}?order_id={so['id']}"
    missing = await ok(await client.get(projected, headers=ws.headers()))
    assert missing["status"] == "unknown"
    assert missing["order_amount"] is None
    await _rate(client, ws, "84.0000")
    preview = await ok(await client.get(projected, headers=ws.headers()))
    assert preview["order_id"] == so["id"]
    assert preview["total"] == preview["order_amount"] == "210000.0000"
    assert (preview["status"], preview["headroom"]) == (status, headroom)
    actual = await ok(await client.get(url, headers=ws.headers()))
    assert actual["order_id"] is None
    assert not actual["open_orders"]
    detail = await ok(await client.get(f"{SO}/{so['id']}", headers=ws.headers()))
    assert detail["version"] == so["version"]
    assert detail["credit_hold"] is None


async def test_credit_projection_requires_visible_draft_of_same_party(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    buyer, product = await customer(client, ws), await acetone(client, ws)
    so = await sales_order(client, ws, buyer, product)
    url = f"{API}/parties/{buyer}/exposure?order_id={so['id']}"
    viewer, _ = await member_headers(client, ws, Role.VIEWER)
    assert (await client.get(url, headers=viewer)).status_code == 403
    second = await customer(client, ws)
    assert (await client.get(url.replace(buyer, second), headers=ws.headers())).status_code == 404
    foreign = await customer(client, other_ws)
    assert (
        await client.get(url.replace(buyer, foreign), headers=other_ws.headers())
    ).status_code == 404
    dxb = await dubai_entity(client, ws)
    finance, member = await member_headers(client, ws, Role.FINANCE)
    await ok(
        await client.put(
            f"{API}/workspace/members/{member}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=ws.headers(),
        )
    )
    assert (await client.get(url, headers=finance)).status_code == 404
    await _rate(client, ws)
    assert (await transition(client, ws, f"{SO}/{so['id']}", "confirmed")).status_code == 200
    assert (await client.get(url, headers=ws.headers())).status_code == 404
