"""Job work orders through the API (#301, ADR 0414): material issued from lots (stock movement
`issue_job_work`, refused beyond the lot), receipts of output, scrap and returned material that
settle issues and create `job_work` lots with the cost roll-up, the material balance with its loss
warning, linked service bills, transitions, audit and events, the pack's return period with its
reminder timer, tenant isolation, permissions and idempotency. Synthetic data only."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.audit import AuditLog, DomainEvent
from app.models.notification import Notification
from app.models.outbox import Timer
from app.packs.base import CountryPack
from app.packs.registry import get_pack
from app.services.timer_dispatch_service import TimerDispatchService
from tests.integration.buying.support import (
    API,
    BILLS,
    LOTS,
    NOW,
    TODAY,
    ctx,
    if_match,
    ok,
    opening_lot,
    party,
    post,
    problem,
    product,
    warehouse,
)
from tests.integration.conftest import Workspace
from tests.integration.masters.support import dubai_entity, location, member_headers

JW = f"{API}/job-work-orders"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@dataclass(frozen=True)
class World:
    worker: str
    other_supplier: str
    customer: str
    grey: str  # grey fabric, in KGM
    dyed: str  # dyed fabric, in MTR


@pytest.fixture
async def w(client: httpx.AsyncClient, ws: Workspace) -> World:
    return World(
        worker=await party(client, ws, "Synthetic Dyers", ["supplier"], "IN"),
        other_supplier=await party(client, ws, "Other Mills Synthetic", ["supplier"], "IN"),
        customer=await party(client, ws, "Rotterdam Textiles Synthetic BV", ["customer"], "NL"),
        grey=await product(client, ws, "Grey fabric (synthetic)", bag_kg=None, drum_kg=None),
        dyed=await product(
            client, ws, "Dyed fabric (synthetic)", unit="MTR", bag_kg=None, drum_kg=None
        ),
    )


def order_body(w: World, **kw: Any) -> dict[str, Any]:
    return {
        "job_worker_id": w.worker,
        "process": "Reactive dyeing, navy shade",
        "output_product_id": w.dyed,
        "output_quantity": "4850",
        "output_unit": "MTR",
        "allowed_loss_pct": "3",
        "charge_amount": "0.5",
        "charge_basis": "per_unit",
        "currency": "USD",
        **kw,
    }


async def create(client: httpx.AsyncClient, ws: Workspace, w: World, **kw: Any) -> dict[str, Any]:
    return dict(await post(client, JW, order_body(w, **kw), ws.headers()))


async def issue(
    client: httpx.AsyncClient,
    ws: Workspace,
    order: dict[str, Any],
    body: dict[str, Any],
    code: int = 201,
) -> Any:
    r = await client.post(f"{JW}/{order['id']}/issues", json=body, headers=ws.headers())
    return ok(r, code) if code < 300 else r


async def receive(
    client: httpx.AsyncClient, ws: Workspace, order: dict[str, Any], body: dict[str, Any]
) -> httpx.Response:
    return await client.post(f"{JW}/{order['id']}/receipts", json=body, headers=ws.headers())


def line(kind: str, product_id: str, qty: str, unit: str, *uses: dict[str, Any]) -> Any:
    return {"kind": kind, "product_id": product_id, "quantity": qty, "unit": unit,
            "consumptions": list(uses)}  # fmt: skip


def use(issue_id: str, qty: str, unit: str = "KGM", loss: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"issue_id": issue_id, "quantity": qty, "unit": unit}
    if loss is not None:
        out["loss_quantity"] = loss
    return out


async def grey_lot(
    client: httpx.AsyncClient, ws: Workspace, w: World, qty: str = "5000", **kw: Any
) -> dict[str, Any]:
    return await opening_lot(
        client, ws, w.grey, qty, unit_cost=kw.pop("cost", "2"), cost_currency="USD", **kw
    )


async def sent(
    client: httpx.AsyncClient, ws: Workspace, w: World, qty: str = "5000", **kw: Any
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """An order with `qty` KGM of grey fabric issued from a lot: (order, issue, lot)."""
    lot = await grey_lot(client, ws, w, qty)
    order = await create(client, ws, w, **kw)
    order = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.grey,
            "lot_id": lot["id"],
            "quantity": qty,
            "unit": "KGM",
            "issued_on": TODAY.isoformat(),
            "dispatch_ref": "JWC-0042",
        },
    )
    return order, order["issues"][0], lot


async def events(ws: Workspace, subject_id: str) -> list[str]:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        rows = await s.execute(
            select(DomainEvent.type)
            .where(DomainEvent.subject_id == uuid.UUID(subject_id))
            .order_by(DomainEvent.id)
        )
        return [str(t) for t in rows.scalars()]


# ---------------------------------------------------------------- AC1: issues from lots


async def test_ac1_issue_from_a_lot_records_it_and_moves_the_stock(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, lot = await sent(client, ws, w)
    assert order["ref"].startswith("JW-")
    assert order["status"] == "issued"
    assert iss["lot_id"] == lot["id"]
    assert iss["lot_ref"] == lot["ref"]
    assert (iss["quantity"], iss["unit"], iss["dispatch_ref"]) == ("5000.0000", "KGM", "JWC-0042")
    assert iss["goods_class"] == "input"
    assert iss["open_quantity"] == "5000.0000"
    after = ok(await client.get(f"{LOTS}/{lot['id']}", headers=ws.headers()))
    assert after["on_hand_qty"] == "0.0000"
    assert after["available_qty"] == "0.0000"
    [moved] = [m for m in after["movements"] if m["kind"] == "issue_job_work"]
    assert moved["quantity"] == "-5000.0000"
    assert order["ref"] in moved["reference"]
    assert "job_work.material_issued" in await events(ws, order["id"])
    assert "job_work.issued" in await events(ws, order["id"])


async def test_ac1_more_than_the_lot_holds_is_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    lot = await grey_lot(client, ws, w, "100")
    order = await create(client, ws, w)
    r = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.grey,
            "lot_id": lot["id"],
            "quantity": "100.5",
            "unit": "KGM",
            "issued_on": TODAY.isoformat(),
        },
        code=422,
    )
    body = problem(r, 422, "lot_insufficient")
    assert body["details"]["available"] == "100"
    still = ok(await client.get(f"{LOTS}/{lot['id']}", headers=ws.headers()))
    assert still["on_hand_qty"] == "100.0000"
    again = ok(await client.get(f"{JW}/{order['id']}", headers=ws.headers()))
    assert again["issues"] == []
    assert again["status"] == "draft"


async def test_ac1_a_lot_of_another_product_is_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    lot = await grey_lot(client, ws, w, "100")
    order = await create(client, ws, w)
    r = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.dyed,
            "lot_id": lot["id"],
            "quantity": "10",
            "unit": "MTR",
            "issued_on": TODAY.isoformat(),
        },
        code=422,
    )
    problem(r, 422, "lot_product_mismatch")


async def test_ac1_material_not_in_stock_is_recorded_without_a_movement(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w)
    order = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.grey,
            "quantity": "250",
            "unit": "KGM",
            "issued_on": TODAY.isoformat(),
            "goods_class": "capital_goods",
        },
    )
    [iss] = order["issues"]
    assert iss["lot_id"] is None
    assert iss["lot_quantity"] is None
    assert iss["goods_class"] == "capital_goods"
    assert order["balance"]["sent"] == "250.0000"


@pytest.mark.parametrize(
    ("zone", "hour", "minute", "offset"),
    [
        ("Asia/Kolkata", 18, 29, 0),
        ("Asia/Kolkata", 18, 30, 1),
        ("UTC", 23, 59, 0),
        ("UTC", 24, 0, 1),
    ],
)
async def test_job_work_business_date(
    client: httpx.AsyncClient,
    ws: Workspace,
    w: World,
    zone: str,
    hour: int,
    minute: int,
    offset: int,
) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as session:
        await session.execute(
            text("UPDATE tenants SET timezone = :z WHERE id = :t"), {"z": zone, "t": ws.tenant_id}
        )
    order = await create(client, ws, w)
    lot = await grey_lot(client, ws, w)
    now = NOW.replace(hour=0, minute=0) + timedelta(hours=hour, minutes=minute)
    today = (TODAY + timedelta(days=offset)).isoformat()
    tomorrow = (TODAY + timedelta(days=offset + 1)).isoformat()
    with clock.frozen_at(now):
        base = {"product_id": w.grey, "lot_id": lot["id"], "quantity": "10", "unit": "KGM"}
        future = await issue(client, ws, order, {**base, "issued_on": tomorrow}, code=422)
        problem(future, 422, "future_date")
        order = await issue(client, ws, order, {**base, "issued_on": today})
        used = use(order["issues"][0]["id"], "10")
        body = {"lines": [line("output", w.dyed, "10", "MTR", used)]}
        future = await receive(client, ws, order, {**body, "received_on": tomorrow})
        problem(future, 422, "future_date")
        ok(await receive(client, ws, order, {**body, "received_on": today}), 201)


async def test_ac1_future_issue_date_and_wrong_unit_are_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w)
    base = {"product_id": w.grey, "quantity": "1", "unit": "KGM"}
    r = await issue(
        client,
        ws,
        order,
        {**base, "issued_on": (TODAY + timedelta(days=1)).isoformat()},
        code=422,
    )
    problem(r, 422, "future_date")
    r = await issue(client, ws, order, {**base, "unit": "MTR", "issued_on": TODAY.isoformat()}, 422)
    problem(r, 422, "unit_not_convertible")


# ---------------------------------------------------------------- AC2 + AC3: receipts, balance


async def test_ac2_ac3_the_ticket_example_receipt_lots_cost_and_balance(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, lot = await sent(client, ws, w)
    body = {
        "received_on": TODAY.isoformat(),
        "return_ref": "SD/RET/118",
        "lines": [
            line("output", w.dyed, "4700", "MTR", use(iss["id"], "4750", loss="190")),
            line("scrap", w.grey, "60", "KGM", use(iss["id"], "60")),
        ],
    }
    got = ok(await receive(client, ws, order, body), 201)
    assert got["status"] == "partly_received"
    [rc] = got["receipts"]
    assert rc["return_ref"] == "SD/RET/118"
    output, scrap = rc["lines"]
    # (4,940 kg at USD 2 + 4,700 m x USD 0.5) / 4,700 m.
    expected = (Decimal(4940) * 2 + Decimal(4700) * Decimal("0.5")) / 4700
    assert Decimal(output["unit_cost"]) == expected.quantize(Decimal("0.0001"))
    assert output["cost_currency"] == "USD"
    assert not output["cost_incomplete"]
    assert scrap["unit_cost"] is None
    assert scrap["lot_id"] is not None

    made = ok(await client.get(f"{LOTS}/{output['lot_id']}", headers=ws.headers()))
    assert made["source"] == "job_work"
    assert made["job_work_order_id"] == order["id"]
    assert made["job_work_receipt_id"] == rc["id"]
    assert (made["on_hand_qty"], made["unit"]) == ("4700.0000", "MTR")
    assert made["location_id"] == lot["location_id"]
    assert made["supplier_id"] == w.worker
    assert made["movements"][0]["kind"] == "receipt"

    b = got["balance"]
    assert (b["unit"], b["sent"], b["consumed"], b["scrap"], b["loss"], b["open"]) == (
        "KGM",
        "5000.0000",
        "4750.0000",
        "60.0000",
        "190.0000",
        "0.0000",
    )
    assert b["loss_pct"] == "3.8000"
    assert b["result"] == "warn"
    assert b["message"] == "Loss 3.8% is above the allowed 3%"
    assert (b["received_output"], b["expected_output"]) == ("4700.0000", "4850.0000")
    assert got["issues"][0]["open_quantity"] == "0.0000"
    assert "job_work.received" in await events(ws, order["id"])
    assert "job_work.partly_received" in await events(ws, order["id"])


async def test_ac2_settling_more_than_an_issue_holds_is_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "100", output_quantity="100")
    first = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "40", "MTR", use(iss["id"], "60", loss="1"))],
    }
    ok(await receive(client, ws, order, first), 201)
    second = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "40", "MTR", use(iss["id"], "39", loss="1"))],
    }
    body = problem(await receive(client, ws, order, second), 422, "issue_balance_exceeded")
    assert (body["details"]["open"], body["details"]["asked"]) == ("39", "40")
    # Two lines of one receipt count together too.
    both = {
        "received_on": TODAY.isoformat(),
        "lines": [
            line("output", w.dyed, "10", "MTR", use(iss["id"], "20")),
            line("scrap", w.grey, "20", "KGM", use(iss["id"], "20")),
        ],
    }
    problem(await receive(client, ws, order, both), 422, "issue_balance_exceeded")
    again = ok(await client.get(f"{JW}/{order['id']}", headers=ws.headers()))
    assert len(again["receipts"]) == 1


async def test_ac2_the_expected_output_completes_the_order(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "100", output_quantity="90")
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "90", "MTR", use(iss["id"], "97", loss="3"))],
    }
    got = ok(await receive(client, ws, order, body), 201)
    assert got["status"] == "completed"
    assert got["balance"]["result"] == "ok"
    assert "job_work.completed" in await events(ws, order["id"])
    late = {
        "received_on": TODAY.isoformat(),
        "lines": [line("scrap", w.grey, "0.1", "KGM", use(iss["id"], "0.1"))],
    }
    problem(await receive(client, ws, order, late), 409, "not_editable")


async def test_ac2_returned_material_goes_back_into_stock_at_its_cost(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, lot = await sent(client, ws, w, "100")
    wrong_product = {
        "received_on": TODAY.isoformat(),
        "lines": [line("returned_material", w.dyed, "20", "MTR", use(iss["id"], "20"))],
    }
    problem(await receive(client, ws, order, wrong_product), 422, "returned_product_mismatch")
    short = {
        "received_on": TODAY.isoformat(),
        "lines": [line("returned_material", w.grey, "20", "KGM", use(iss["id"], "19"))],
    }
    problem(await receive(client, ws, order, short), 422, "returned_quantity_mismatch")
    good = {
        "received_on": TODAY.isoformat(),
        "lines": [line("returned_material", w.grey, "20", "KGM", use(iss["id"], "20"))],
    }
    got = ok(await receive(client, ws, order, good), 201)
    [back] = got["receipts"][0]["lines"]
    assert (back["unit_cost"], back["cost_currency"]) == ("2.0000", "USD")
    assert got["status"] == "issued"  # no output yet
    assert got["issues"][0]["returned_quantity"] == "20.0000"
    assert got["issues"][0]["open_quantity"] == "80.0000"
    returned = ok(await client.get(f"{LOTS}/{back['lot_id']}", headers=ws.headers()))
    assert returned["on_hand_qty"] == "20.0000"
    assert returned["location_id"] == lot["location_id"]


async def test_ac2_output_of_another_product_is_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "100")
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.grey, "10", "KGM", use(iss["id"], "10"))],
    }
    problem(await receive(client, ws, order, body), 422, "output_product_mismatch")
    alien = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "10", "MTR", use(str(uuid.uuid4()), "10"))],
    }
    problem(await receive(client, ws, order, alien), 422, "issue_not_found")


async def test_ac2_material_without_a_cost_leaves_the_cost_incomplete(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w, output_quantity="100")
    order = await issue(
        client,
        ws,
        order,
        {"product_id": w.grey, "quantity": "100", "unit": "KGM", "issued_on": TODAY.isoformat()},
    )
    iss = order["issues"][0]
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "50", "MTR", use(iss["id"], "50"))],
    }
    # Not sent from a lot: nothing says where the goods go.
    problem(await receive(client, ws, order, body), 422, "location_required")
    body["location_id"] = await warehouse(client, ws)
    got = ok(await receive(client, ws, order, body), 201)
    [out] = got["receipts"][0]["lines"]
    assert out["unit_cost"] is None
    assert out["cost_incomplete"] is True
    assert out["lot_id"] is not None


async def test_ac2_cost_converts_to_the_order_currency(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    ok(
        await client.post(
            f"{API}/fx-rates",
            json={"base": "USD", "quote": "INR", "rate": "84", "rate_date": TODAY.isoformat()},
            headers=ws.headers(),
        ),
        201,
    )
    lot = await opening_lot(client, ws, w.grey, "100", unit_cost="84", cost_currency="INR")
    order = await create(client, ws, w, output_quantity="100", charge_amount="1")
    order = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.grey,
            "lot_id": lot["id"],
            "quantity": "100",
            "unit": "KGM",
            "issued_on": TODAY.isoformat(),
        },
    )
    iss = order["issues"][0]
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "100", "MTR", use(iss["id"], "100"))],
    }
    got = ok(await receive(client, ws, order, body), 201)
    [out] = got["receipts"][0]["lines"]
    # INR 8,400 = USD 100 of fabric + USD 100 of charge, over 100 m.
    assert (out["unit_cost"], out["cost_currency"]) == ("2.0000", "USD")


async def test_ac2_lump_sum_charge_is_shared_by_output(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(
        client, ws, w, "100", output_quantity="100", charge_basis="lump_sum", charge_amount="400"
    )
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "50", "MTR", use(iss["id"], "50"))],
    }
    got = ok(await receive(client, ws, order, body), 201)
    # (50 kg x USD 2 + USD 400 x 50/100) / 50 m = USD 6.
    assert got["receipts"][0]["lines"][0]["unit_cost"] == "6.0000"


# ---------------------------------------------------------------- AC4: bills, transitions, audit


async def service_bill(
    client: httpx.AsyncClient, ws: Workspace, supplier: str, **kw: Any
) -> dict[str, Any]:
    body = {
        "kind": "service",
        "supplier_id": supplier,
        "supplier_bill_number": f"SD-{uuid.uuid4().hex[:6]}",
        "bill_date": TODAY.isoformat(),
        "currency": "USD",
        "lines": [
            {
                "cost_category": "processing",
                "description": "Dyeing charges, navy shade",
                "amount": "2350.00",
                "tax_amount": "0",
            }
        ],
        **kw,
    }
    return dict(await post(client, BILLS, body, ws.headers()))


async def test_ac4_the_job_workers_service_bill_is_linked(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, _, _ = await sent(client, ws, w, "10")
    bill = await service_bill(client, ws, w.worker)
    assert bill["lines"][0]["cost_category"] == "processing"
    url = f"{JW}/{order['id']}/bills"
    linked = ok(await client.post(url, json={"vendor_bill_id": bill["id"]}, headers=ws.headers()))
    assert linked["vendor_bill_ids"] == [bill["id"]]
    assert linked["bills"][0]["ref"] == bill["ref"]
    # Linking again changes nothing.
    again = ok(await client.post(url, json={"vendor_bill_id": bill["id"]}, headers=ws.headers()))
    assert again["vendor_bill_ids"] == [bill["id"]]
    assert again["version"] == linked["version"]
    other = await service_bill(client, ws, w.other_supplier)
    problem(
        await client.post(url, json={"vendor_bill_id": other["id"]}, headers=ws.headers()),
        422,
        "bill_supplier_mismatch",
    )
    problem(
        await client.post(url, json={"vendor_bill_id": str(uuid.uuid4())}, headers=ws.headers()),
        404,
    )
    ops = await ws.add_member(Role.OPS)
    seen = ok(await client.get(f"{JW}/{order['id']}", headers=ops))
    assert seen["vendor_bill_ids"] == [bill["id"]]
    assert seen["bills"] == []  # bill headers need finance access
    gone = ok(await client.delete(f"{url}/{bill['id']}", headers=ws.headers()))
    assert gone["vendor_bill_ids"] == []
    problem(await client.delete(f"{url}/{bill['id']}", headers=ws.headers()), 404)
    assert {"job_work.bill_linked", "job_work.bill_unlinked"} <= set(await events(ws, order["id"]))


async def test_ac4_transitions_follow_the_table(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    draft = await create(client, ws, w)
    url = f"{JW}/{draft['id']}/transitions"
    h = if_match(ws.headers(), draft["version"])
    problem(await client.post(url, json={"to": "issued"}, headers=h), 409, "transition_not_allowed")
    problem(
        await client.post(url, json={"to": "completed"}, headers=h), 409, "transition_not_allowed"
    )
    problem(await client.post(url, json={"to": "cancelled"}, headers=h), 422, "reason_required")
    cancelled = ok(
        await client.post(url, json={"to": "cancelled", "reason": "Buyer cancelled"}, headers=h)
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["status_reason"] == "Buyer cancelled"
    assert cancelled["allowed_transitions"] == []

    order, iss, _ = await sent(client, ws, w, "100")
    url = f"{JW}/{order['id']}/transitions"
    stale = if_match(ws.headers(), order["version"] - 1)
    problem(await client.post(url, json={"to": "in_process"}, headers=stale), 412)
    moved = ok(
        await client.post(
            url, json={"to": "in_process"}, headers=if_match(ws.headers(), order["version"])
        )
    )
    assert moved["status"] == "in_process"
    # Material is still at the job worker: it must come back before cancelling.
    body = problem(
        await client.post(
            url,
            json={"to": "cancelled", "reason": "Process failed"},
            headers=if_match(ws.headers(), moved["version"]),
        ),
        409,
        "transition_not_allowed",
    )
    assert "100 KGM" in body["detail"]
    back = {
        "received_on": TODAY.isoformat(),
        "lines": [line("returned_material", w.grey, "100", "KGM", use(iss["id"], "100"))],
    }
    returned = ok(await receive(client, ws, order, back), 201)
    done = ok(
        await client.post(
            url,
            json={"to": "cancelled", "reason": "Process failed"},
            headers=if_match(ws.headers(), returned["version"]),
        )
    )
    assert done["status"] == "cancelled"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        audit = list(
            (
                await s.execute(
                    select(AuditLog.summary).where(AuditLog.subject_id == uuid.UUID(order["id"]))
                )
            ).scalars()
        )
    assert any("created" in (a or "") for a in audit)
    assert any("in_process to cancelled" in (a or "") for a in audit)
    assert "job_work.cancelled" in await events(ws, order["id"])


async def test_ac4_only_a_draft_is_edited_with_if_match(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w)
    url = f"{JW}/{order['id']}"
    problem(await client.patch(url, json={"process": "Milling"}, headers=ws.headers()), 428)
    edited = ok(
        await client.patch(
            url,
            json={"process": "Milling", "allowed_loss_pct": "2.5"},
            headers=if_match(ws.headers(), order["version"]),
        )
    )
    assert (edited["process"], edited["allowed_loss_pct"]) == ("Milling", "2.5000")
    assert edited["version"] == order["version"] + 1
    problem(
        await client.patch(
            url, json={"charge_basis": None}, headers=if_match(ws.headers(), edited["version"])
        ),
        422,
        "charge_incomplete",
    )
    issued, _, _ = await sent(client, ws, w, "1")
    problem(
        await client.patch(
            f"{JW}/{issued['id']}",
            json={"process": "Other"},
            headers=if_match(ws.headers(), issued["version"]),
        ),
        409,
        "not_editable",
    )


# ---------------------------------------------------------------- AC5: isolation, roles, input


async def test_ac5_create_checks_the_job_worker_and_the_charge(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    r = await client.post(JW, json=order_body(w, job_worker_id=w.customer), headers=ws.headers())
    problem(r, 422, "party_role_mismatch")
    r = await client.post(JW, json=order_body(w, currency="XYZ"), headers=ws.headers())
    problem(r, 422, "currency_invalid")
    r = await client.post(JW, json=order_body(w, charge_basis=None), headers=ws.headers())
    problem(r, 422, "charge_incomplete")
    r = await client.post(JW, json=order_body(w, output_unit="KGM"), headers=ws.headers())
    problem(r, 422, "unit_not_convertible")


async def test_ac5_idempotent_create_and_list_filters(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    h = {**ws.headers(), "Idempotency-Key": f"jw-{uuid.uuid4().hex}"}
    first = ok(await client.post(JW, json=order_body(w), headers=h), 201)
    second = ok(await client.post(JW, json=order_body(w), headers=h), 201)
    assert first["id"] == second["id"]
    await sent(client, ws, w, "1")
    drafts = ok(await client.get(JW, params={"status": "draft"}, headers=ws.headers()))
    assert [o["id"] for o in drafts["items"]] == [first["id"]]
    mine = ok(await client.get(JW, params={"job_worker_id": w.worker}, headers=ws.headers()))
    assert len(mine["items"]) == 2
    page = ok(await client.get(JW, params={"limit": 1}, headers=ws.headers()))
    assert len(page["items"]) == 1
    assert page["next_cursor"]
    rest = ok(
        await client.get(
            JW, params={"limit": 1, "cursor": page["next_cursor"]}, headers=ws.headers()
        )
    )
    assert rest["items"][0]["id"] != page["items"][0]["id"]


async def test_ac5_another_workspace_sees_nothing(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "10")
    them = other_ws.headers()
    url = f"{JW}/{order['id']}"
    problem(await client.get(url, headers=them), 404)
    problem(
        await client.patch(url, json={"process": "x"}, headers=if_match(them, order["version"])),
        404,
    )
    r = await client.post(
        f"{url}/issues",
        json={"product_id": w.grey, "quantity": "1", "unit": "KGM", "issued_on": "2026-12-01"},
        headers=them,
    )
    problem(r, 404)
    r = await client.post(
        f"{url}/receipts",
        json={
            "received_on": "2026-12-01",
            "lines": [line("output", w.dyed, "1", "MTR", use(iss["id"], "1"))],
        },
        headers=them,
    )
    problem(r, 404)
    assert ok(await client.get(JW, headers=them))["items"] == []


async def test_ac5_reading_needs_trade_read_and_writing_trade_write(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w)
    viewer = await ws.add_member(Role.VIEWER)
    ok(await client.get(f"{JW}/{order['id']}", headers=viewer))
    problem(await client.post(JW, json=order_body(w), headers=viewer), 403)
    r = await client.post(
        f"{JW}/{order['id']}/issues",
        json={"product_id": w.grey, "quantity": "1", "unit": "KGM", "issued_on": "2026-12-01"},
        headers=viewer,
    )
    problem(r, 403)
    ops = await ws.add_member(Role.OPS)
    ok(await client.post(JW, json=order_body(w), headers=ops), 201)


# ---------------------------------------------------------------- AC6: the return period


def _with_period(days: int) -> Any:
    def packs(code: str | None) -> CountryPack:
        return replace(
            get_pack(code),
            job_work_return_days=(("input", days), ("capital_goods", days * 3)),
            job_work_document_types=("JOB_WORK_CHALLAN",),
        )

    return packs


async def _timers(ws: Workspace, order_id: str) -> list[Timer]:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        rows = await s.execute(
            select(Timer)
            .where(Timer.subject_id == uuid.UUID(order_id), Timer.kind == "job_work.return_due")
            .order_by(Timer.due_at)
        )
        return list(rows.scalars())


async def test_ac6_the_pack_period_sets_due_back_and_arms_the_reminder(
    client: httpx.AsyncClient, ws: Workspace, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.job_work_service.get_pack", _with_period(40))
    order, iss, _ = await sent(client, ws, w, "100")
    due = TODAY + timedelta(days=40)
    assert iss["due_back_on"] == due.isoformat()
    assert order["required_documents"] == ["JOB_WORK_CHALLAN"]
    timers = await _timers(ws, order["id"])
    assert [t.due_at for t in timers] == [
        datetime.combine(due - timedelta(days=30), datetime.min.time(), tzinfo=UTC),
        datetime.combine(due, datetime.min.time(), tzinfo=UTC),
    ]
    assert timers[0].payload["issue_id"] == iss["id"]

    later = NOW + timedelta(days=11)
    service = TimerDispatchService(ws.sessions)
    with clock.frozen_at(later):
        await service.fire_due(ctx(ws), now=later)
        await service.fire_due(ctx(ws), now=later)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        notes = list(
            (
                await s.execute(
                    select(Notification).where(Notification.subject_id == uuid.UUID(order["id"]))
                )
            ).scalars()
        )
    assert len(notes) == 1  # the owner, once
    assert order["ref"] in notes[0].title
    assert "100 KGM still out" in notes[0].title
    assert "job_work.return_due" in await events(ws, order["id"])


async def test_ac6_settled_material_raises_no_reminder(
    client: httpx.AsyncClient, ws: Workspace, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.job_work_service.get_pack", _with_period(40))
    order, iss, _ = await sent(client, ws, w, "100", output_quantity="90")
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "90", "MTR", use(iss["id"], "100"))],
    }
    ok(await receive(client, ws, order, body), 201)
    later = NOW + timedelta(days=41)
    with clock.frozen_at(later):
        await TimerDispatchService(ws.sessions).fire_due(ctx(ws), now=later)
    assert "job_work.return_due" not in await events(ws, order["id"])


async def test_ac6_global_pack_arms_no_timer(
    client: httpx.AsyncClient, ws: Workspace, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.job_work_service.get_pack", lambda code: get_pack(None))
    order, iss, _ = await sent(client, ws, w, "10")
    assert iss["due_back_on"] is None
    assert order["required_documents"] == []
    assert await _timers(ws, order["id"]) == []


# ---------------------------------------------------------------- review round


def _in(ws: Workspace, entity_id: str) -> dict[str, str]:
    return {**ws.headers(), "X-Entity-Id": entity_id}


async def test_ac2_open_material_keeps_the_order_partly_received_until_settled(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "100", output_quantity="90")
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "90", "MTR", use(iss["id"], "50"))],
    }
    got = ok(await receive(client, ws, order, body), 201)
    # All the output is in, but 50 KGM is still at the job worker.
    assert got["status"] == "partly_received"
    assert got["issues"][0]["open_quantity"] == "50.0000"
    url = f"{JW}/{order['id']}/transitions"
    refused = problem(
        await client.post(
            url, json={"to": "completed"}, headers=if_match(ws.headers(), got["version"])
        ),
        409,
        "transition_not_allowed",
    )
    assert "50 KGM" in refused["detail"]
    # The rest comes back late as scrap: that settles the issue and completes the order.
    late = {
        "received_on": TODAY.isoformat(),
        "lines": [line("scrap", w.grey, "50", "KGM", use(iss["id"], "50"))],
    }
    done = ok(await receive(client, ws, order, late), 201)
    assert done["status"] == "completed"
    assert done["issues"][0]["open_quantity"] == "0.0000"
    assert "job_work.completed" in await events(ws, order["id"])


async def test_ac2_manual_completion_once_everything_is_settled(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(client, ws, w, "100", output_quantity="90")
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [line("output", w.dyed, "40", "MTR", use(iss["id"], "100"))],
    }
    got = ok(await receive(client, ws, order, body), 201)
    assert got["status"] == "partly_received"  # short on output, nothing open
    done = ok(
        await client.post(
            f"{JW}/{order['id']}/transitions",
            json={"to": "completed"},
            headers=if_match(ws.headers(), got["version"]),
        )
    )
    assert done["status"] == "completed"


async def test_ac2_lump_sum_charge_is_not_charged_twice_for_extra_output(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, iss, _ = await sent(
        client, ws, w, "100", output_quantity="50", charge_basis="lump_sum", charge_amount="400"
    )
    body = {
        "received_on": TODAY.isoformat(),
        "lines": [
            line("output", w.dyed, "50", "MTR", use(iss["id"], "50")),
            line("output", w.dyed, "50", "MTR", use(iss["id"], "50")),
        ],
    }
    got = ok(await receive(client, ws, order, body), 201)
    first, second = got["receipts"][0]["lines"]
    # (50 kg x USD 2 + USD 400) / 50 m, then the extra 50 m carry material only.
    assert (first["unit_cost"], second["unit_cost"]) == ("10.0000", "2.0000")


async def test_ac1_a_lot_of_another_entity_is_refused(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    dxb = await dubai_entity(client, ws)
    place = await location(client, ws, country="AE", city="Dubai", entity_id=dxb["id"])
    lot = await grey_lot(client, ws, w, "100", location=place["id"])
    order = await create(client, ws, w)
    assert order["entity_id"] != dxb["id"]
    r = await issue(
        client,
        ws,
        order,
        {
            "product_id": w.grey,
            "lot_id": lot["id"],
            "quantity": "10",
            "unit": "KGM",
            "issued_on": TODAY.isoformat(),
        },
        code=422,
    )
    problem(r, 422, "lot_entity_mismatch")
    still = ok(await client.get(f"{LOTS}/{lot['id']}", headers=ws.headers()))
    assert still["on_hand_qty"] == "100.0000"


async def test_ac4_a_bill_of_another_entity_is_not_linked(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    dxb = await dubai_entity(client, ws)
    order = await create(client, ws, w)
    body = {
        "kind": "service",
        "supplier_id": w.worker,
        "supplier_bill_number": f"SD-{uuid.uuid4().hex[:6]}",
        "bill_date": TODAY.isoformat(),
        "currency": "USD",
        "lines": [
            {
                "cost_category": "processing",
                "description": "Dyeing charges, navy shade",
                "amount": "100.00",
                "tax_amount": "0",
            }
        ],
    }
    bill = dict(await post(client, BILLS, body, _in(ws, dxb["id"])))
    r = await client.post(
        f"{JW}/{order['id']}/bills", json={"vendor_bill_id": bill["id"]}, headers=ws.headers()
    )
    problem(r, 404, "bill_not_found")


async def test_ac4_a_stale_if_match_answers_before_a_missing_reason(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    draft = await create(client, ws, w)
    stale = if_match(ws.headers(), draft["version"] - 1)
    r = await client.post(
        f"{JW}/{draft['id']}/transitions", json={"to": "cancelled"}, headers=stale
    )
    problem(r, 412)


async def test_ac4_bills_stay_on_a_cancelled_order(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order = await create(client, ws, w)
    bill = await service_bill(client, ws, w.worker)
    url = f"{JW}/{order['id']}/bills"
    linked = ok(await client.post(url, json={"vendor_bill_id": bill["id"]}, headers=ws.headers()))
    cancelled = ok(
        await client.post(
            f"{JW}/{order['id']}/transitions",
            json={"to": "cancelled", "reason": "Buyer cancelled"},
            headers=if_match(ws.headers(), linked["version"]),
        )
    )
    problem(await client.delete(f"{url}/{bill['id']}", headers=ws.headers()), 409, "not_editable")
    assert ok(await client.get(f"{JW}/{order['id']}", headers=ws.headers()))["vendor_bill_ids"] == [
        bill["id"]
    ]
    assert cancelled["status"] == "cancelled"


async def test_ac5_a_member_limited_to_one_entity_sees_only_its_orders(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    dxb = await dubai_entity(client, ws)
    home = await create(client, ws, w)
    dubai = dict(await post(client, JW, order_body(w), _in(ws, dxb["id"])))
    assert dubai["entity_id"] == dxb["id"]
    member, member_id = await member_headers(client, ws, Role.OPS)
    ok(
        await client.put(
            f"{API}/workspace/members/{member_id}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=ws.headers(),
        )
    )
    listed = ok(await client.get(JW, headers=member))["items"]
    assert [o["id"] for o in listed] == [dubai["id"]]
    problem(await client.get(f"{JW}/{home['id']}", headers=member), 404)
    ok(await client.get(f"{JW}/{dubai['id']}", headers=member))
