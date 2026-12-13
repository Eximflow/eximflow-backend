"""Lots, stock, allocations, movements, FEFO and expiry alerts through the API (ADR 0140):
opening stock, holds, allocations to order and shipment lines with their guards, the ledger,
grouped stock views with pages, FEFO suggestions, expiry timers, cost visibility and tenant
isolation."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.outbox import Timer
from app.models.task import Task
from app.services.timer_dispatch_service import TimerDispatchService
from tests.integration.buying.support import (
    LOTS,
    NOW,
    SETTINGS,
    SHIP,
    SO,
    STOCK,
    TODAY,
    Masters,
    ctx,
    if_match,
    masters,
    ok,
    opening_lot,
    post,
    problem,
    sales_order,
    warehouse,
)
from tests.integration.conftest import Workspace

FEFO = f"{STOCK}/fefo-suggestion"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
async def m(client: httpx.AsyncClient, ws: Workspace) -> Masters:
    return await masters(client, ws)


def days(n: int) -> Any:
    return TODAY + timedelta(days=n)


async def allocate(
    client: httpx.AsyncClient, ws: Workspace, lot_id: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(f"{LOTS}/{lot_id}/allocations", json=body, headers=ws.headers())


async def move(
    client: httpx.AsyncClient, ws: Workspace, lot_id: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"{LOTS}/{lot_id}/movements", json={"reason": "Count", **body}, headers=ws.headers()
    )


# ---------------------------------------------------------------- opening stock and edits


async def test_opening_stock_is_a_lot_with_its_movement(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    r = await client.post(
        LOTS,
        json={
            "product_id": m.sorbitol,
            "quantity": "40",
            "unit": "XBG",
            "location_id": await warehouse(client, ws),
            "batch_number": "OB-1",
            "expires_on": days(200).isoformat(),
            "unit_cost": "2.4000",
            "cost_currency": "USD",
            "reason": "Opening balance",
        },
        headers=ws.headers(),
    )
    lot = ok(r, 201)
    assert r.headers["ETag"] == f'W/"{lot["version"]}"'
    assert lot["ref"].startswith("LOT-26-")
    assert (lot["source"], lot["on_hand_qty"], lot["unit"]) == ("opening", "1000.0000", "KGM")
    assert (lot["available_qty"], lot["expiry_state"]) == ("1000.0000", "ok")
    assert [(mv["kind"], mv["quantity"], mv["reason"]) for mv in lot["movements"]] == [
        ("opening", "1000.0000", "Opening balance")
    ]
    viewer = await ws.add_member(Role.VIEWER)
    seen = ok(await client.get(f"{LOTS}/{lot['id']}", headers=viewer))
    assert seen["costs_visible"] is False
    assert seen["unit_cost"] is None
    assert seen["cost_currency"] is None
    assert lot["unit_cost"] == "2.4000"
    for term in (lot["ref"], "OB-1", lot["product_sku"], lot["product_name"]):
        found = ok(await client.get(LOTS, params={"q": term.lower()}, headers=ws.headers()))
        assert [row["id"] for row in found["items"]] == [lot["id"]]
    missing = ok(await client.get(LOTS, params={"q": "O%1"}, headers=ws.headers()))
    assert not missing["items"]


@pytest.mark.parametrize("field", ["product_id", "supplier_id"])
async def test_opening_stock_needs_known_masters(
    client: httpx.AsyncClient, ws: Workspace, m: Masters, field: str
) -> None:
    body = {
        "product_id": m.sorbitol,
        "quantity": "1",
        "location_id": await warehouse(client, ws),
        "reason": "Opening balance",
        field: str(uuid.uuid4()),
    }
    r = await client.post(LOTS, json=body, headers=ws.headers())
    problem(r, 422, field.replace("_id", "_not_found"))


async def test_opening_stock_needs_a_place_a_reason_and_dates_in_order(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    base = {"product_id": m.sorbitol, "quantity": "1", "reason": "Opening balance"}
    assert (await client.post(LOTS, json=base, headers=ws.headers())).status_code == 422
    no_reason = {**base, "location_id": await warehouse(client, ws)}
    no_reason.pop("reason")
    assert (await client.post(LOTS, json=no_reason, headers=ws.headers())).status_code == 422
    bad_dates = {
        **base,
        "location_id": await warehouse(client, ws),
        "manufactured_on": days(10).isoformat(),
        "expires_on": days(5).isoformat(),
    }
    assert (await client.post(LOTS, json=bad_dates, headers=ws.headers())).status_code == 422


async def test_hold_release_and_edit_a_lot(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.sorbitol, "100", expires=days(90))
    url = f"{LOTS}/{lot['id']}"
    assert (await client.patch(url, json={"notes": "x"}, headers=ws.headers())).status_code == 428
    stale = await client.patch(url, json={"notes": "x"}, headers=if_match(ws.headers(), 9))
    assert stale.status_code == 412
    no_reason = await client.patch(
        url, json={"status": "on_hold"}, headers=if_match(ws.headers(), lot["version"])
    )
    problem(no_reason, 422, "hold_reason")
    held = ok(
        await client.patch(
            url,
            json={"status": "on_hold", "hold_reason": "Awaiting QC"},
            headers=if_match(ws.headers(), lot["version"]),
        )
    )
    assert (held["status"], held["hold_reason"], held["available_qty"]) == (
        "on_hold",
        "Awaiting QC",
        "0.0000",
    )
    released = ok(
        await client.patch(
            url,
            json={"status": "available", "batch_number": "NB-9"},
            headers=if_match(ws.headers(), held["version"]),
        )
    )
    assert (released["status"], released["hold_reason"], released["batch_number"]) == (
        "available",
        None,
        "NB-9",
    )
    bad = await client.patch(
        url,
        json={"manufactured_on": days(100).isoformat()},
        headers=if_match(ws.headers(), released["version"]),
    )
    problem(bad, 422, "dates_in_order")
    assert (
        await client.patch(
            url, json={"status": "reversed"}, headers=if_match(ws.headers(), released["version"])
        )
    ).status_code == 422


# ---------------------------------------------------------------- allocations


async def test_allocate_to_a_sales_order_line_up_to_what_it_needs(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol, "500")
    so_line = so["lines"][0]["id"]
    a = await opening_lot(client, ws, m.sorbitol, "1000", expires=days(100))
    b = await opening_lot(client, ws, m.sorbitol, "1000", expires=days(200))
    first = ok(
        await allocate(client, ws, a["id"], {"sales_order_line_id": so_line, "quantity": "300"}),
        201,
    )
    assert (first["allocated_qty"], first["available_qty"]) == ("300.0000", "700.0000")
    [alloc] = first["allocations"]
    assert alloc["target"] == "sales_order_line"
    assert alloc["target_ref"] == f"{so['ref']} · line 1"
    assert (alloc["sales_order_id"], alloc["remaining_qty"], alloc["unit"]) == (
        so["id"],
        "300.0000",
        "KGM",
    )
    # 16 bags = 400 kg: 300 + 400 > 500, counted over every lot.
    over = await allocate(
        client, ws, b["id"], {"sales_order_line_id": so_line, "quantity": "16", "unit": "XBG"}
    )
    body = problem(over, 409, "over_allocation")
    assert (body["details"]["needed"], body["details"]["allocated"]) == ("500", "300")
    second = ok(
        await allocate(
            client, ws, b["id"], {"sales_order_line_id": so_line, "quantity": "8", "unit": "XBG"}
        ),
        201,
    )
    assert second["allocations"][0]["entered_qty"] == "8.0000"
    assert second["allocations"][0]["entered_unit"] == "XBG"
    assert second["allocated_qty"] == "200.0000"
    problem(
        await allocate(client, ws, a["id"], {"sales_order_line_id": so_line, "quantity": "1"}),
        409,
        "over_allocation",
    )


async def test_allocation_guards(client: httpx.AsyncClient, ws: Workspace, m: Masters) -> None:
    so = await sales_order(client, ws, m, m.sorbitol, "5000")
    so_line = so["lines"][0]["id"]
    small = await opening_lot(client, ws, m.sorbitol, "100")
    problem(
        await allocate(
            client, ws, small["id"], {"sales_order_line_id": so_line, "quantity": "101"}
        ),
        409,
        "insufficient_stock",
    )
    other = await opening_lot(client, ws, m.citric, "100")
    problem(
        await allocate(client, ws, other["id"], {"sales_order_line_id": so_line, "quantity": "1"}),
        422,
        "product_mismatch",
    )
    expired = await opening_lot(client, ws, m.sorbitol, "100", expires=days(-1))
    assert expired["expiry_state"] == "expired"
    assert expired["available_qty"] == "0.0000"
    problem(
        await allocate(
            client, ws, expired["id"], {"sales_order_line_id": so_line, "quantity": "1"}
        ),
        409,
        "lot_expired",
    )
    held = ok(
        await client.patch(
            f"{LOTS}/{small['id']}",
            json={"status": "on_hold", "hold_reason": "QC"},
            headers=if_match(ws.headers(), small["version"]),
        )
    )
    problem(
        await allocate(client, ws, held["id"], {"sales_order_line_id": so_line, "quantity": "1"}),
        409,
        "lot_on_hold",
    )
    problem(
        await allocate(
            client, ws, other["id"], {"sales_order_line_id": str(uuid.uuid4()), "quantity": "1"}
        ),
        422,
        "order_line_not_found",
    )
    both = await allocate(
        client,
        ws,
        other["id"],
        {"sales_order_line_id": so_line, "shipment_line_id": so_line, "quantity": "1"},
    )
    assert both.status_code == 422
    stale = await client.post(
        f"{LOTS}/{other['id']}/allocations",
        json={"sales_order_line_id": so_line, "quantity": "1"},
        headers=if_match(ws.headers(), 99),
    )
    assert stale.status_code == 412


async def test_no_allocation_to_a_cancelled_order(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol)
    ok(
        await client.post(
            f"{SO}/{so['id']}/transitions",
            json={"to": "cancelled", "reason": "Buyer withdrew"},
            headers=ws.headers(),
        )
    )
    lot = await opening_lot(client, ws, m.sorbitol, "100")
    problem(
        await allocate(
            client, ws, lot["id"], {"sales_order_line_id": so["lines"][0]["id"], "quantity": "1"}
        ),
        409,
        "order_not_open",
    )


async def test_allocate_to_a_shipment_line(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol, "500")
    ok(await client.post(f"{SO}/{so['id']}/issue-proforma", json={}, headers=ws.headers()))
    ok(
        await client.post(
            f"{SO}/{so['id']}/transitions", json={"to": "confirmed"}, headers=ws.headers()
        )
    )
    ship = await post(
        client, f"{SO}/{so['id']}/shipments", {"pol": "INNSA", "pod": "NLRTM"}, ws.headers()
    )
    [sline] = ok(await client.get(f"{SHIP}/{ship['id']}/lines", headers=ws.headers()))
    lot = await opening_lot(client, ws, m.sorbitol, "1000")
    made = ok(
        await allocate(client, ws, lot["id"], {"shipment_line_id": sline["id"], "quantity": "500"}),
        201,
    )
    [alloc] = made["allocations"]
    assert (alloc["target"], alloc["shipment_id"]) == ("shipment_line", ship["id"])
    assert alloc["target_ref"] == f"{ship['ref']} · line 1"
    problem(
        await allocate(client, ws, lot["id"], {"shipment_line_id": sline["id"], "quantity": "1"}),
        409,
        "over_allocation",
    )


async def test_release_an_allocation(client: httpx.AsyncClient, ws: Workspace, m: Masters) -> None:
    so = await sales_order(client, ws, m, m.sorbitol)
    lot = await opening_lot(client, ws, m.sorbitol, "1000")
    made = ok(
        await allocate(
            client, ws, lot["id"], {"sales_order_line_id": so["lines"][0]["id"], "quantity": "250"}
        ),
        201,
    )
    alloc_id = made["allocations"][0]["id"]
    url = f"{LOTS}/{lot['id']}/allocations/{alloc_id}"
    released = ok(
        await client.delete(url, params={"reason": "Buyer delayed"}, headers=ws.headers())
    )
    [alloc] = released["allocations"]
    assert (alloc["status"], alloc["release_reason"], alloc["remaining_qty"]) == (
        "released",
        "Buyer delayed",
        "0.0000",
    )
    assert released["allocated_qty"] == "0.0000"
    problem(await client.delete(url, headers=ws.headers()), 409, "allocation_not_active")
    missing = await client.delete(
        f"{LOTS}/{lot['id']}/allocations/{uuid.uuid4()}", headers=ws.headers()
    )
    assert missing.status_code == 404


# ---------------------------------------------------------------- movements


async def test_issue_against_an_allocation_until_consumed(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol)
    lot = await opening_lot(client, ws, m.sorbitol, "1000")
    made = ok(
        await allocate(
            client, ws, lot["id"], {"sales_order_line_id": so["lines"][0]["id"], "quantity": "300"}
        ),
        201,
    )
    alloc_id = made["allocations"][0]["id"]
    too_much = await move(
        client, ws, lot["id"], {"kind": "issue", "quantity": "301", "allocation_id": alloc_id}
    )
    problem(too_much, 409, "allocation_too_large")
    part = ok(
        await move(
            client,
            ws,
            lot["id"],
            {
                "kind": "issue",
                "quantity": "8",
                "unit": "XBG",
                "allocation_id": alloc_id,
                "reference": "SHP-1",
            },
        ),
        201,
    )
    assert (part["on_hand_qty"], part["allocated_qty"]) == ("800.0000", "100.0000")
    assert part["allocations"][0]["issued_qty"] == "200.0000"
    rest = ok(
        await move(
            client, ws, lot["id"], {"kind": "issue", "quantity": "100", "allocation_id": alloc_id}
        ),
        201,
    )
    assert rest["allocations"][0]["status"] == "consumed"
    assert (rest["on_hand_qty"], rest["allocated_qty"]) == ("700.0000", "0.0000")
    assert [mv["kind"] for mv in rest["movements"]] == ["opening", "issue", "issue"]
    assert rest["movements"][1]["allocation_id"] == alloc_id
    problem(
        await move(
            client, ws, lot["id"], {"kind": "issue", "quantity": "1", "allocation_id": alloc_id}
        ),
        409,
        "allocation_not_active",
    )


async def test_free_stock_bounds_issues_write_offs_and_negative_adjustments(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol)
    lot = await opening_lot(client, ws, m.sorbitol, "100")
    ok(
        await allocate(
            client, ws, lot["id"], {"sales_order_line_id": so["lines"][0]["id"], "quantity": "60"}
        ),
        201,
    )
    for kind, qty in (("issue", "41"), ("write_off", "41"), ("adjustment", "-41")):
        problem(
            await move(client, ws, lot["id"], {"kind": kind, "quantity": qty}),
            409,
            "insufficient_stock",
        )
    up = ok(await move(client, ws, lot["id"], {"kind": "adjustment", "quantity": "5"}), 201)
    assert up["on_hand_qty"] == "105.0000"
    written = ok(await move(client, ws, lot["id"], {"kind": "write_off", "quantity": "45"}), 201)
    assert (written["on_hand_qty"], written["allocated_qty"], written["available_qty"]) == (
        "60.0000",
        "60.0000",
        "0.0000",
    )
    assert written["movements"][-1]["balance_after"] == "60.0000"


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"kind": "issue", "quantity": "0"}, 422, "movement_quantity"),
        ({"kind": "issue", "quantity": "-1"}, 422, "movement_quantity"),
        (
            {"kind": "adjustment", "quantity": "1", "allocation_id": str(uuid.UUID(int=1))},
            422,
            "allocation_for_issue",
        ),
        ({"kind": "issue", "quantity": "1", "occurred_on": "2026-12-03"}, 422, "future_date"),
        ({"kind": "issue", "quantity": "1", "unit": "C62"}, 422, "unit_not_convertible"),
    ],
)
async def test_movement_rules(
    client: httpx.AsyncClient,
    ws: Workspace,
    m: Masters,
    body: dict[str, Any],
    status: int,
    code: str,
) -> None:
    lot = await opening_lot(client, ws, m.sorbitol, "100")
    problem(await move(client, ws, lot["id"], body), status, code)


async def test_held_and_expired_lots_are_written_off_not_issued(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    expired = await opening_lot(client, ws, m.sorbitol, "10", expires=days(-3))
    problem(
        await move(client, ws, expired["id"], {"kind": "issue", "quantity": "1"}),
        409,
        "lot_expired",
    )
    gone = ok(await move(client, ws, expired["id"], {"kind": "write_off", "quantity": "10"}), 201)
    assert gone["on_hand_qty"] == "0.0000"


# ---------------------------------------------------------------- stock views


async def test_stock_by_product_location_and_lot(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    so = await sales_order(client, ws, m, m.sorbitol)
    a = await opening_lot(client, ws, m.sorbitol, "1000", expires=days(20))
    await opening_lot(
        client,
        ws,
        m.sorbitol,
        "500",
        expires=days(300),
        location=await warehouse(client, ws, "WH-2"),
    )
    held = await opening_lot(client, ws, m.sorbitol, "50", expires=days(400))
    await opening_lot(client, ws, m.citric, "75")
    ok(
        await allocate(
            client, ws, a["id"], {"sales_order_line_id": so["lines"][0]["id"], "quantity": "200"}
        ),
        201,
    )
    ok(
        await client.patch(
            f"{LOTS}/{held['id']}",
            json={"status": "on_hold", "hold_reason": "QC"},
            headers=if_match(ws.headers(), held["version"]),
        )
    )
    by_product = {
        r["product_id"]: r for r in ok(await client.get(STOCK, headers=ws.headers()))["items"]
    }
    s = by_product[m.sorbitol]
    assert (s["on_hand"], s["allocated"], s["available"], s["blocked"], s["lots"]) == (
        "1550.0000",
        "200.0000",
        "1300.0000",
        "50.0000",
        3,
    )
    assert (s["expires_on"], s["expiry_state"]) == (days(20).isoformat(), "expiring")
    assert by_product[m.citric]["expiry_state"] == "no_expiry"

    places = ok(
        await client.get(
            STOCK, params={"group_by": "location", "product_id": m.sorbitol}, headers=ws.headers()
        )
    )["items"]
    assert {(r["location_id"], r["on_hand"]) for r in places} == {
        (await warehouse(client, ws), "1050.0000"),
        (await warehouse(client, ws, "WH-2"), "500.0000"),
    }
    lots = ok(
        await client.get(
            STOCK, params={"group_by": "lot", "product_id": m.sorbitol}, headers=ws.headers()
        )
    )["items"]
    assert next(r["lot_id"] for r in lots) == a["id"]
    assert [r["lot_status"] for r in lots] == ["available", "available", "on_hold"]

    soon = ok(
        await client.get(
            STOCK,
            params={"group_by": "lot", "expiring_within_days": 30},
            headers=ws.headers(),
        )
    )["items"]
    assert [r["lot_id"] for r in soon] == [a["id"]]
    only_here = ok(
        await client.get(
            STOCK, params={"location_id": await warehouse(client, ws, "WH-2")}, headers=ws.headers()
        )
    )["items"]
    assert [(r["product_id"], r["on_hand"]) for r in only_here] == [(m.sorbitol, "500.0000")]

    first = ok(await client.get(STOCK, params={"limit": 1}, headers=ws.headers()))
    assert len(first["items"]) == 1
    assert first["next_cursor"]
    second = ok(
        await client.get(
            STOCK, params={"limit": 1, "cursor": first["next_cursor"]}, headers=ws.headers()
        )
    )
    assert second["items"][0]["product_id"] != first["items"][0]["product_id"]
    assert second["next_cursor"] is None
    for group in ("location", "lot"):
        page = ok(
            await client.get(STOCK, params={"group_by": group, "limit": 2}, headers=ws.headers())
        )
        rest = ok(
            await client.get(
                STOCK,
                params={"group_by": group, "limit": 2, "cursor": page["next_cursor"]},
                headers=ws.headers(),
            )
        )
        assert len(page["items"]) + len(rest["items"]) == (3 if group == "location" else 4)
    bad = await client.get(STOCK, params={"cursor": "garbage"}, headers=ws.headers())
    assert bad.status_code == 400


async def test_empty_lots_show_only_when_asked(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.citric, "10")
    ok(await move(client, ws, lot["id"], {"kind": "write_off", "quantity": "10"}), 201)
    assert ok(await client.get(STOCK, headers=ws.headers()))["items"] == []
    shown = ok(await client.get(STOCK, params={"include_empty": True}, headers=ws.headers()))
    assert shown["items"][0]["on_hand"] == "0.0000"


# ---------------------------------------------------------------- FEFO


async def test_fefo_suggestion(client: httpx.AsyncClient, ws: Workspace, m: Masters) -> None:
    late = await opening_lot(client, ws, m.sorbitol, "300", expires=days(300), batch_number="LATE")
    early = await opening_lot(client, ws, m.sorbitol, "200", expires=days(60), batch_number="EARLY")
    short = await opening_lot(client, ws, m.sorbitol, "999", expires=days(10), batch_number="SHORT")
    none = await opening_lot(client, ws, m.sorbitol, "100", batch_number="NOEXP")
    held = await opening_lot(client, ws, m.sorbitol, "999", expires=days(30))
    ok(
        await client.patch(
            f"{LOTS}/{held['id']}",
            json={"status": "on_hold", "hold_reason": "QC"},
            headers=if_match(ws.headers(), held["version"]),
        )
    )
    s = ok(
        await client.get(
            FEFO,
            params={
                "product_id": m.sorbitol,
                "quantity": "24",
                "unit": "XBG",
                "min_expiry": days(30).isoformat(),
            },
            headers=ws.headers(),
        )
    )
    assert (s["quantity"], s["unit"], s["requested_unit"]) == ("600.0000", "KGM", "XBG")
    assert [(x["lot_id"], x["take"]) for x in s["lots"]] == [
        (early["id"], "200.0000"),
        (late["id"], "300.0000"),
        (none["id"], "100.0000"),
    ]
    assert (s["covered"], s["shortfall"]) == ("600.0000", "0.0000")
    assert {(x["lot_id"], x["reason"]) for x in s["skipped"]} == {
        (short["id"], "expires_too_soon"),
        (held["id"], "on_hold"),
    }
    more = ok(
        await client.get(
            FEFO, params={"product_id": m.sorbitol, "quantity": "5000"}, headers=ws.headers()
        )
    )
    assert more["lots"][0]["lot_id"] == short["id"]
    assert more["shortfall"] == "3401.0000"
    problem(
        await client.get(
            FEFO, params={"product_id": str(uuid.uuid4()), "quantity": "1"}, headers=ws.headers()
        ),
        422,
        "product_not_found",
    )
    assert (
        await client.get(
            FEFO, params={"product_id": m.sorbitol, "quantity": "0"}, headers=ws.headers()
        )
    ).status_code == 422


# ---------------------------------------------------------------- expiry alerts


async def test_expiry_alerts_raise_a_task_once_and_follow_date_changes(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.sorbitol, "100", expires=days(10))
    lot_id = uuid.UUID(lot["id"])
    async with tenant_session(ctx(ws), ws.sessions) as s:
        timers = list(
            (
                await s.execute(
                    select(Timer).where(Timer.subject_id == lot_id).order_by(Timer.due_at)
                )
            ).scalars()
        )
    # 30 days before is past: one alert now, and one on the expiry date.
    assert [(t.kind, t.payload["offset"]) for t in timers] == [
        ("lot.expiry", 30),
        ("lot.expiry", 0),
    ]
    assert timers[1].due_at == datetime.combine(days(10), datetime.min.time(), tzinfo=UTC)

    service = TimerDispatchService(ws.sessions)
    # (Creating products also schedules their search-index timers.)
    assert (await service.fire_due(ctx(ws), now=NOW)).fired >= 1
    assert (await service.fire_due(ctx(ws), now=NOW)).fired == 0
    async with tenant_session(ctx(ws), ws.sessions) as s:
        tasks = list((await s.execute(select(Task).where(Task.record_id == lot_id))).scalars())
        events = list(
            (
                await s.execute(
                    select(DomainEvent).where(
                        DomainEvent.subject_id == lot_id, DomainEvent.type == "lot.expiring"
                    )
                )
            ).scalars()
        )
    assert len(tasks) == 1
    assert tasks[0].record_type == "lot"
    assert tasks[0].title.startswith(f"Lot {lot['ref']}")
    assert len(events) == 1
    assert events[0].payload["days_left"] == 10
    on_lot = ok(
        await client.get(
            "/api/v1/tasks",
            params={"subject_type": "lot", "subject_id": lot["id"]},
            headers=ws.headers(),
        )
    )
    assert len(on_lot["items"]) == 1

    # A new expiry date: the old expiry-day alert is stale and does nothing.
    moved = ok(
        await client.patch(
            f"{LOTS}/{lot['id']}",
            json={"expires_on": days(200).isoformat()},
            headers=if_match(ws.headers(), lot["version"]),
        )
    )
    assert moved["expiry_state"] == "ok"
    later = NOW + timedelta(days=11)
    with clock.frozen_at(later):
        await service.fire_due(ctx(ws), now=later)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        assert (
            len(list((await s.execute(select(Task).where(Task.record_id == lot_id))).scalars()))
            == 1
        )
        expired = (
            await s.execute(
                select(DomainEvent).where(
                    DomainEvent.subject_id == lot_id, DomainEvent.type == "lot.expired"
                )
            )
        ).first()
        assert expired is None
        pending = list(
            (
                await s.execute(
                    select(Timer).where(Timer.subject_id == lot_id, Timer.status == "pending")
                )
            ).scalars()
        )
    assert sorted(t.payload["offset"] for t in pending) == [0, 30]
    assert {t.payload["expires_on"] for t in pending} == {days(200).isoformat()}


async def test_an_emptied_lot_raises_no_alert(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.sorbitol, "100", expires=days(5))
    ok(await move(client, ws, lot["id"], {"kind": "write_off", "quantity": "100"}), 201)
    await TimerDispatchService(ws.sessions).fire_due(ctx(ws), now=NOW)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        tasks = list(
            (await s.execute(select(Task).where(Task.record_id == uuid.UUID(lot["id"])))).scalars()
        )
    assert tasks == []


async def test_alert_days_come_from_the_settings(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    settings = ok(await client.get(SETTINGS, headers=ws.headers()))
    ok(
        await client.put(
            SETTINGS,
            json={**{k: v for k, v in settings.items() if k != "version"}, "expiry_alert_days": 7},
            headers=ws.headers(),
        )
    )
    lot = await opening_lot(client, ws, m.sorbitol, "100", expires=days(60))
    assert lot["expiry_state"] == "ok"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        timers = list(
            (
                await s.execute(select(Timer).where(Timer.subject_id == uuid.UUID(lot["id"])))
            ).scalars()
        )
    assert sorted(t.payload["offset"] for t in timers) == [0, 7]


# ---------------------------------------------------------------- permissions and isolation


async def test_permissions_and_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.sorbitol, "100")
    viewer = await ws.add_member(Role.VIEWER)
    assert ok(await client.get(f"{LOTS}/{lot['id']}", headers=viewer))["id"] == lot["id"]
    assert ok(await client.get(STOCK, headers=viewer))["items"]
    body = {
        "product_id": m.sorbitol,
        "quantity": "1",
        "location_id": await warehouse(client, ws),
        "reason": "x",
    }
    assert (await client.post(LOTS, json=body, headers=viewer)).status_code == 403
    r = await client.post(
        f"{LOTS}/{lot['id']}/movements",
        json={"kind": "write_off", "quantity": "1", "reason": "x"},
        headers=viewer,
    )
    assert r.status_code == 403
    assert (await client.get(f"{LOTS}/{lot['id']}", headers=other_ws.headers())).status_code == 404
    assert ok(await client.get(STOCK, headers=other_ws.headers()))["items"] == []
    assert ok(await client.get(LOTS, headers=other_ws.headers()))["items"] == []
    r = await client.post(
        f"{LOTS}/{lot['id']}/movements",
        json={"kind": "write_off", "quantity": "1", "reason": "x"},
        headers=other_ws.headers(),
    )
    assert r.status_code == 404


async def test_opening_stock_is_idempotent(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    body = {
        "product_id": m.sorbitol,
        "quantity": "5",
        "location_id": await warehouse(client, ws),
        "reason": "OB",
    }
    headers = {**ws.headers(), "Idempotency-Key": "lot-once-1"}
    a = ok(await client.post(LOTS, json=body, headers=headers), 201)
    b = ok(await client.post(LOTS, json=body, headers=headers), 201)
    assert a["id"] == b["id"]
    listed = ok(await client.get(LOTS, params={"product_id": m.sorbitol}, headers=ws.headers()))
    assert len(listed["items"]) == 1


async def test_a_product_with_stock_on_hand_isnt_archived(
    client: httpx.AsyncClient, ws: Workspace, m: Masters
) -> None:
    lot = await opening_lot(client, ws, m.citric, "10")
    product = ok(await client.get(f"/api/v1/products/{m.citric}", headers=ws.headers()))
    r = await client.delete(
        f"/api/v1/products/{m.citric}", headers=if_match(ws.headers(), product["version"])
    )
    body = problem(r, 409, "has_dependents")
    [lots] = [d for d in body["details"]["dependents"] if d["subject_type"] == "lot"]
    assert (lots["count"], lots["refs"]) == (1, [lot["ref"]])
    ok(await move(client, ws, lot["id"], {"kind": "write_off", "quantity": "10"}), 201)
    r = await client.delete(
        f"/api/v1/products/{m.citric}", headers=if_match(ws.headers(), product["version"])
    )
    assert r.status_code == 204, r.text
