"""Sales-order amendments and versions, line cancellation / short-close, fulfilment and the
documents an order requires (SO-02b/c/g, SO-04/05; ADR 0088), over HTTP."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.orders_support import SO, Master, if_match, line, master, transition
from tests.integration.sales.support import confirmed_order, ok, problem


@pytest.fixture
async def m(client: httpx.AsyncClient, ws: Workspace) -> Master:
    return await master(client, ws)


async def _amend(
    client: httpx.AsyncClient,
    ws: Workspace,
    so: dict[str, Any],
    changes: dict[str, Any],
    reason: str = "Buyer's request",
    version: int | None = None,
) -> httpx.Response:
    return await client.post(
        f"{SO}/{so['id']}/amend",
        json={"reason": reason, "changes": changes},
        headers=if_match(ws, so["version"] if version is None else version),
    )


def _line(so: dict[str, Any], **kw: Any) -> dict[str, Any]:
    """An amendment line from an order line, keeping its id."""
    ln = so["lines"][0]
    body: dict[str, Any] = {
        "id": ln["id"],
        "product_id": ln["product_id"],
        "description": ln["description"],
        "quantity": ln["quantity"],
        "unit": ln["unit"],
        "unit_price": ln["unit_price"],
        "unit_cost": ln["unit_cost"],
        "supplier_id": ln["supplier_id"],
    }
    body.update(kw)
    return body


async def _ship(client: httpx.AsyncClient, ws: Workspace, so: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(
        f"{SO}/{so['id']}/shipments",
        json={"pol": "INNSA", "pod": "DEHAM", "origin_country": "IN"},
        headers=ws.headers(),
    )
    return await ok(r, 201)


async def _sail(ws: Workspace, shipment_id: str) -> None:
    """Test shortcut: the ops track at `sailed` (normally the coordinator derives it)."""
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET ops_state = 'sailed' WHERE id = :id"), {"id": shipment_id}
        )


# ---------------------------------------------------------------- amendments (SO-04, SO-02g)


async def test_amend_records_versions_with_field_changes_and_redrafts_the_pi(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    assert so["pi_number"]
    assert so["amendment_no"] == 0
    first = await ok(
        await _amend(
            client,
            ws,
            so,
            {"customer_po_number": "PO-778", "lines": [_line(so, quantity="1200")]},
            reason="Buyer increased the quantity",
        )
    )
    assert first["amendment_no"] == 1
    assert first["lines"][0]["id"] == so["lines"][0]["id"]
    assert first["lines"][0]["quantity"] == "1200.0000"
    assert first["total_amount"] == "1500.0000"
    pi = first["proforma_document"]
    assert pi is not None
    assert (pi["document_type_code"], pi["doc_number"]) == ("PI", so["pi_number"])

    # Notes don't print on the PI: the same document, no new version.
    noted = await ok(await _amend(client, ws, first, {"notes": "Pack in new drums"}))
    assert noted["proforma_document"]["document_version"] == pi["document_version"]
    second = await ok(await _amend(client, ws, noted, {"customer_po_number": "PO-779"}))
    assert second["amendment_no"] == 3
    assert second["proforma_document"]["document_version"] == pi["document_version"] + 1

    versions = await ok(await client.get(f"{SO}/{so['id']}/versions", headers=ws.headers()))
    assert versions["amendment_no"] == 3
    rows = versions["versions"]
    assert [(v["version_no"], v["reason"]) for v in rows] == [
        (0, None),
        (1, "Buyer increased the quantity"),
        (2, "Buyer's request"),
        (3, "Buyer's request"),
    ]
    changes = rows[1]["changes"]
    assert changes["lines.1.quantity"] == {"from": "1000.0000", "to": "1200.0000"}
    assert changes["customer_po_number"] == {"from": None, "to": "PO-778"}
    assert changes["total_amount"] == {"from": "1250.0000", "to": "1500.0000"}
    assert rows[0]["snapshot"]["lines"][0]["quantity"] == "1000.0000"
    assert rows[1]["snapshot"]["order"]["total_amount"] == "1500.0000"
    # Viewers see the history without what we pay.
    viewer = await ws.add_member(Role.VIEWER)
    hidden = await ok(await client.get(f"{SO}/{so['id']}/versions", headers=viewer))
    assert "unit_cost" not in hidden["versions"][0]["snapshot"]["lines"][0]
    assert "margin_pct" not in hidden["versions"][1]["snapshot"]["order"]
    history = await ok(
        await client.get(
            "/api/v1/audit",
            params={"subject_type": "sales_order", "subject_id": so["id"]},
            headers=ws.headers(),
        )
    )
    amended = [e for e in history["items"] if "Amended" in (e["summary"] or "")]
    assert len(amended) == 3


async def test_amend_adds_and_removes_free_lines(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    extra = line(m.toluene, "50", "2.0000")
    added = await ok(await _amend(client, ws, so, {"lines": [_line(so), extra]}))
    assert [ln["line_no"] for ln in added["lines"]] == [1, 2]
    versions = await ok(await client.get(f"{SO}/{so['id']}/versions", headers=ws.headers()))
    assert versions["versions"][1]["changes"]["lines.2"]["from"] is None
    removed = await ok(await _amend(client, ws, added, {"lines": [_line(added)]}))
    assert [ln["line_no"] for ln in removed["lines"]] == [1]


async def test_amend_guards(client: httpx.AsyncClient, ws: Workspace, m: Master) -> None:
    so = await confirmed_order(client, ws, m)
    url = f"{SO}/{so['id']}/amend"
    body = {"reason": "x", "changes": {"notes": "y"}}
    problem(await client.post(url, json=body, headers=ws.headers()), 428)
    problem(await _amend(client, ws, so, {"notes": "y"}, version=so["version"] + 3), 412)
    problem(await _amend(client, ws, so, {"lines": [_line(so)]}), 409, "amend_nothing")
    problem(
        await client.post(
            url, json={"reason": "x", "changes": {}}, headers=if_match(ws, so["version"])
        ),
        422,
    )
    problem(
        await client.post(
            url, json={"changes": {"notes": "y"}}, headers=if_match(ws, so["version"])
        ),
        422,
    )
    unknown = _line(so, id=so["id"])
    problem(await _amend(client, ws, so, {"lines": [unknown]}), 422, "amend_line_unknown")
    # On a supplier PO: can't be removed or change product.
    await ok(await client.post(f"{SO}/{so['id']}/purchase-orders", headers=ws.headers()), 201)
    so = await ok(await client.get(f"{SO}/{so['id']}", headers=ws.headers()))
    other = line(m.toluene, "10", "1.0000")
    problem(await _amend(client, ws, so, {"lines": [other]}), 409, "line_in_use")
    problem(
        await _amend(client, ws, so, {"lines": [_line(so, product_id=m.toluene)]}),
        409,
        "line_in_use",
    )
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.post(url, json=body, headers={**viewer, "If-Match": f'W/"{so["version"]}"'})
    problem(r, 403)


async def test_amend_cant_go_below_what_is_shipping(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    await _ship(client, ws, so)
    so = await ok(await client.get(f"{SO}/{so['id']}", headers=ws.headers()))
    body = problem(
        await _amend(client, ws, so, {"lines": [_line(so, quantity="900")]}),
        409,
        "quantity_below_committed",
    )
    assert body["details"]["minimum"] == "1000.0000"
    more = await ok(await _amend(client, ws, so, {"lines": [_line(so, quantity="1100")]}))
    assert more["lines"][0]["quantity"] == "1100.0000"


async def test_closed_cancelled_and_archived_orders_arent_amended(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    so = await ok(await transition(client, ws, f"{SO}/{so['id']}", "cancelled", reason="Lost"))
    problem(await _amend(client, ws, so, {"notes": "x"}), 409, "amend_status")
    draft_body = {
        "customer_id": m.customer,
        "currency": "USD",
        "incoterm": "FOB",
        "lines": [line(m.acetone)],
    }
    draft = await ok(await client.post(SO, json=draft_body, headers=ws.headers()), 201)
    amended = await ok(await _amend(client, ws, draft, {"notes": "Drafts amend too"}))
    assert amended["amendment_no"] == 1
    assert amended["proforma_document"] is None
    r = await client.delete(f"{SO}/{draft['id']}", headers=if_match(ws, amended["version"]))
    assert r.status_code == 204
    problem(
        await _amend(client, ws, amended, {"notes": "x"}, version=amended["version"] + 1),
        409,
        "subject_archived",
    )


# ---------------------------------------------------------------- cancel / short-close (SO-05)


async def test_cancel_part_then_short_close(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    lid = so["lines"][0]["id"]
    url = f"{SO}/{so['id']}/lines/{lid}/cancel"
    part = await ok(
        await client.post(url, json={"qty": "100", "reason": "Buyer reduced"}, headers=ws.headers())
    )
    assert part["lines"][0]["cancelled_qty"] == "100.0000"
    assert part["lines"][0]["quantity"] == "1000.0000"  # the priced quantity stays
    assert part["total_amount"] == so["total_amount"]
    too_much = await client.post(url, json={"qty": "901", "reason": "x"}, headers=ws.headers())
    body = problem(too_much, 409, "cancel_too_much")
    assert body["details"]["open"] == "900.0000"
    closed = await ok(await client.post(url, json={"reason": "Short-close"}, headers=ws.headers()))
    assert closed["lines"][0]["cancelled_qty"] == "1000.0000"
    problem(
        await client.post(url, json={"reason": "again"}, headers=ws.headers()),
        409,
        "nothing_to_cancel",
    )
    fulfilment = await ok(await client.get(f"{SO}/{so['id']}/fulfilment", headers=ws.headers()))
    kinds = [(c["kind"], c["quantity"]) for c in fulfilment["lines"][0]["cancellations"]]
    assert kinds == [("cancel", "100.0000"), ("short_close", "900.0000")]
    assert fulfilment["lines"][0]["balance"] == "0.0000"


async def test_cancel_refusals(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, m: Master
) -> None:
    draft_body = {
        "customer_id": m.customer,
        "currency": "USD",
        "incoterm": "FOB",
        "lines": [line(m.acetone)],
    }
    draft = await ok(await client.post(SO, json=draft_body, headers=ws.headers()), 201)
    lid = draft["lines"][0]["id"]
    r = await client.post(
        f"{SO}/{draft['id']}/lines/{lid}/cancel", json={"reason": "x"}, headers=ws.headers()
    )
    problem(r, 409, "cancel_status")
    so = await confirmed_order(client, ws, m)
    r = await client.post(
        f"{SO}/{so['id']}/lines/{lid}/cancel", json={"reason": "x"}, headers=ws.headers()
    )
    problem(r, 404)
    real = f"{SO}/{so['id']}/lines/{so['lines'][0]['id']}/cancel"
    problem(await client.post(real, json={"qty": "0", "reason": "x"}, headers=ws.headers()), 422)
    problem(await client.post(real, json={"qty": "1"}, headers=ws.headers()), 422)
    problem(await client.post(real, json={"reason": "x"}, headers=other_ws.headers()), 404)
    problem(
        await client.post(real, json={"reason": "x"}, headers=if_match(ws, so["version"] + 9)), 412
    )
    # Everything on a shipment: nothing open to cancel.
    await _ship(client, ws, so)
    problem(
        await client.post(real, json={"reason": "x"}, headers=ws.headers()),
        409,
        "nothing_to_cancel",
    )


# ---------------------------------------------------------------- fulfilment (SO-02b)


async def test_fulfilment_counts_allocated_shipped_and_purchased(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    url = f"{SO}/{so['id']}/fulfilment"
    empty = await ok(await client.get(url, headers=ws.headers()))
    first = empty["lines"][0]
    assert (first["ordered"], first["allocated"], first["shipped"], first["balance"]) == (
        "1000.0000",
        "0.0000",
        "0.0000",
        "1000.0000",
    )
    assert empty["fully_shipped"] is False
    await ok(await client.post(f"{SO}/{so['id']}/purchase-orders", headers=ws.headers()), 201)
    shipment = await _ship(client, ws, so)
    planned = (await ok(await client.get(url, headers=ws.headers())))["lines"][0]
    assert (planned["allocated"], planned["unallocated"], planned["shipped"]) == (
        "1000.0000",
        "0.0000",
        "0.0000",
    )
    assert planned["purchased"] == "1000.0000"
    assert planned["shipments"][0]["ref"] == shipment["ref"]
    assert planned["shipments"][0]["shipped"] is False
    await _sail(ws, shipment["id"])
    sailed = await ok(await client.get(url, headers=ws.headers()))
    assert sailed["lines"][0]["shipped"] == "1000.0000"
    assert sailed["lines"][0]["balance"] == "0.0000"
    assert sailed["fully_shipped"] is True
    viewer = await ws.add_member(Role.VIEWER)
    assert (await ok(await client.get(url, headers=viewer)))["ref"] == so["ref"]


async def test_cancelled_shipments_dont_count(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    shipment = await _ship(client, ws, so)
    r = await client.post(
        f"/api/v1/shipments/{shipment['id']}/transitions",
        json={"track": "shipment", "to": "cancelled", "reason": "Booked twice"},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    line_ = (await ok(await client.get(f"{SO}/{so['id']}/fulfilment", headers=ws.headers())))[
        "lines"
    ][0]
    assert (line_["allocated"], line_["shipments"]) == ("0.0000", [])
    assert Decimal(line_["unallocated"]) == Decimal(1000)


# ---------------------------------------------------------------- required documents (SO-02c)


async def test_required_documents_come_from_the_rule_packs(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    url = f"{SO}/{so['id']}/requirements"
    found = await ok(await client.get(url, headers=ws.headers()))
    facts = found["facts"]
    assert (facts["trade_direction"], facts["origin_country"], facts["destination_country"]) == (
        "export",
        "IN",
        "DE",
    )
    assert (facts["transport_mode"], facts["incoterm"], facts["payment_method"]) == (
        "sea",
        "FOB",
        "advance",
    )
    assert found["source"] in ("starter", "tenant")
    codes = {d["document_type_code"]: d for d in found["documents"]}
    assert codes, "the starter packs require documents for an export to the EU"
    assert all(
        d["status"] in ("missing", "received", "in_review", "approved") for d in codes.values()
    )
    air = await ok(await client.get(url, params={"mode": "air"}, headers=ws.headers()))
    assert air["facts"]["transport_mode"] == "air"
    problem(await client.get(url, params={"mode": "teleport"}, headers=ws.headers()), 422)


async def test_order_document_preview_includes_matching_buyer_rules(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    await ok(
        await client.post(
            f"/api/v1/parties/{m.customer}/document-requirements",
            json={
                "document_type_code": "COO",
                "needed_by_stage": "docs",
                "wording": "Buyer needs the original",
                "conditions": {"transport_modes": ["sea"]},
            },
            headers=ws.headers(),
        ),
        201,
    )
    for mode in ("sea", "air"):
        data = await ok(
            await client.get(f"{SO}/{so['id']}/requirements?mode={mode}", headers=ws.headers())
        )
        matching = [
            doc
            for doc in data["documents"]
            if doc["document_type_code"] == "COO"
            and any(reason["pack_code"] == "buyer" for reason in doc["reasons"])
        ]
        if mode == "sea":
            [coo] = matching
            assert any("Buyer needs the original" in note for note in coo["notes"])
            assert coo["status"] == "missing"
        else:
            assert not matching


@pytest.mark.parametrize("cancelled", ["2.50", "8.25"])
async def test_supplier_orders_exclude_cancelled_demand(
    client: httpx.AsyncClient, ws: Workspace, m: Master, cancelled: str
) -> None:
    so = await confirmed_order(client, ws, m, qty="8.25")
    url = f"{SO}/{so['id']}"
    lid = so["lines"][0]["id"]
    await ok(
        await client.post(
            f"{url}/lines/{lid}/cancel",
            json={"qty": cancelled, "reason": "Buyer reduced"},
            headers=ws.headers(),
        )
    )
    result = await client.post(f"{url}/purchase-orders", headers=ws.headers())
    if cancelled == "8.25":
        assert result.status_code == 409
        expected = "0.0000"
    else:
        split = await ok(result, 201)
        assert len(split["purchase_orders"]) == 1
        expected = "5.7500"
        assert split["purchase_orders"][0]["lines"][0]["quantity"] == expected
        assert (
            await client.post(f"{url}/purchase-orders", headers=ws.headers())
        ).status_code == 409
    detail = await ok(await client.get(f"{url}/fulfilment", headers=ws.headers()))
    assert detail["lines"][0]["ordered"] == "8.2500"
    assert detail["lines"][0]["purchased"] == expected


async def test_supplier_order_skips_short_closed_line_in_mixed_order(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    so = await confirmed_order(client, ws, m)
    extra = line(m.toluene, "50", "2.0000", unit_cost="1.0000", supplier_id=m.supplier)
    await ok(await _amend(client, ws, so, {"lines": [_line(so), extra]}))
    url = f"{SO}/{so['id']}"
    lid = so["lines"][0]["id"]
    await ok(
        await client.post(
            f"{url}/lines/{lid}/cancel", json={"reason": "Short close"}, headers=ws.headers()
        )
    )
    split = await ok(await client.post(f"{url}/purchase-orders", headers=ws.headers()), 201)
    assert split["skipped"] == [{"line_id": lid, "line_no": 1, "reason": "cancelled"}]
    assert len(split["purchase_orders"]) == 1
    lines = split["purchase_orders"][0]["lines"]
    assert len(lines) == 1
    assert lines[0]["quantity"] == "50.0000"
