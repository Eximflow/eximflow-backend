"""Money at risk #909 over HTTP: overdue unpaid scrip sales as `scrip_sale_unpaid` lines, the
snapshot counting the money once, permissions, entity scope, tenant isolation and the government
view. Clock frozen at 2026-12-01 10:00 UTC; IN workspace, INR scrips; synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from tests.integration.alerts.test_alerts_api import ENTITIES, _ctx, _rows
from tests.integration.conftest import Workspace
from tests.integration.money.support import DASHBOARD
from tests.integration.money_at_risk.test_money_at_risk_api import (
    MAR,
    REFRESH,
    _limited,
    _table,
    amounts,
)
from tests.integration.payments.support import NOW, ok
from tests.integration.payments.test_scrip_sales_api import (
    buyer,
    receive,
    record,
    reverse,
    sell,
    unreceive,
)

pytestmark = pytest.mark.integration

KIND = "scrip_sale_unpaid"
GOV = f"{MAR}/government"
OVERDUE = {"on": "2026-11-20", "payment_due_on": "2026-11-25"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


async def mar(client: httpx.AsyncClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    return ok(await client.get(MAR, params=params, headers=headers))


async def snapshot(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    return ok(await client.post(REFRESH, headers=headers))


def lines(d: dict[str, Any]) -> list[dict[str, Any]]:
    return [i for i in d["items"] if i["kind"] == KIND]


async def sql(ws: Workspace, statement: str, **params: Any) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(text(statement), params)


async def sold(
    client: httpx.AsyncClient, ws: Workspace, price: str = "122500", **kw: Any
) -> dict[str, Any]:
    made = await record(client, ws, issued_on="2026-11-10")
    return await sell(client, ws, made, "125000", price, **{**OVERDUE, **kw})


async def test_ac1_overdue_open_sales_are_listed(client: httpx.AsyncClient, ws: Workspace) -> None:
    owner = ws.headers()
    buyer_id = await buyer(client, ws)
    first = await sold(client, ws, buyer_party_id=buyer_id)
    movement = first["movements"][0]["id"]

    d = await mar(client, owner)
    [line] = lines(d)
    assert (line["currency"], line["amount"], line["due_on"], line["days_left"]) == (
        "INR",
        "122500.0000",
        "2026-11-25",
        -6,
    )
    assert line["suggested_action"] == {
        "code": "chase_scrip_buyer",
        "label": "Chase the scrip buyer",
    }
    assert line["kind_label"] == "Scrip sales not paid"
    assert line["subject"]["type"] == "scrip_sale"
    assert line["subject"]["id"] == movement
    assert line["subject"]["href"] == "/payments/incentives/scrips"
    assert line["suggested_party_id"] is None
    assert line["key"] == f"{KIND}:scrip_sale:{movement}:INR"
    assert first["number"] in line["explanation"]
    assert "Synthetic Imports LLP" in line["explanation"]
    assert [k["kind"] for k in d["kinds"]][-1] == KIND
    assert amounts(d["total"]) == [("INR", "122500.0000", 1)]
    dash = ok(await client.get(DASHBOARD, headers=owner))
    assert dash["money_at_risk"]["total"] == d["total"]

    # Part paid: the remainder.
    ok(await receive(client, ws, first, "60000"))
    assert lines(await mar(client, owner))[0]["amount"] == "62500.0000"

    # Not listed: due today, paid, not tracked, a reversed transfer, an archived scrip.
    await sold(client, ws, payment_due_on="2026-12-01")
    await sold(client, ws, price="0")
    paid = await sold(client, ws, price="1000")
    ok(await receive(client, ws, paid, "1000"))
    untracked = await sold(client, ws)
    await sql(
        ws,
        "UPDATE scrip_movements SET payment_status = 'not_tracked' WHERE id = :id",
        id=uuid.UUID(untracked["movements"][0]["id"]),
    )
    gone = await sold(client, ws)
    ok(await reverse(client, ws, gone, gone["movements"][0]["id"]))
    archived = await sold(client, ws)
    await sql(
        ws, "UPDATE scrips SET archived_at = now() WHERE id = :id", id=uuid.UUID(archived["id"])
    )
    d = await mar(client, owner)
    assert [i["subject"]["id"] for i in lines(d)] == [movement]
    assert amounts(d["total"]) == [("INR", "62500.0000", 1)]

    # Two sales of the same scrip are two lines.
    twice = await record(client, ws, issued_on="2026-11-10")
    twice = await sell(client, ws, twice, "50000", "40000", **OVERDUE)
    twice = await sell(client, ws, twice, "50000", "40000", **OVERDUE)
    ids = {m["id"] for m in twice["movements"]}
    assert len(ids) == 2
    d = await mar(client, owner)
    assert {i["subject"]["id"] for i in lines(d)} == ids | {movement}

    # The kind filter returns only these lines.
    only = await mar(client, owner, kind=[KIND])
    assert {i["subject"]["id"] for i in only["items"]} == ids | {movement}
    other = await mar(client, owner, kind=["scrip_expiring"])
    assert lines(other) == []


async def test_ac2_snapshot_counts_the_money_once(client: httpx.AsyncClient, ws: Workspace) -> None:
    owner = ws.headers()

    # (a) The buyer pays the rest: recovered, the amount last seen.
    plain = await sold(client, ws)
    plain_key = f"{KIND}:scrip_sale:{plain['movements'][0]['id']}:INR"
    await snapshot(client, owner)
    rows = await _table(ws)
    assert plain_key in rows
    paid = ok(await receive(client, ws, plain, "122500"))
    report = await snapshot(client, owner)
    assert report["items"] == []
    row = (await _table(ws))[plain_key]
    # kind, currency, first, last, first_seen, last_seen, resolved_on, resolution, recovered
    assert (row[0], row[7], row[8]) == (KIND, "recovered", Decimal("122500"))
    assert paid["movements"][0]["payment_status"] == "paid"

    # (b) The receipts and the transfer are reversed: cleared.
    second = await sold(client, ws)
    key = f"{KIND}:scrip_sale:{second['movements'][0]['id']}:INR"
    await snapshot(client, owner)
    got = ok(await receive(client, ws, second, "100"))
    got = ok(await unreceive(client, ws, got, got["movements"][0]["receipts"][0]["id"]))
    ok(await reverse(client, ws, got, got["movements"][0]["id"]))
    await snapshot(client, owner)
    row = (await _table(ws))[key]
    assert (row[7], row[8]) == ("cleared", None)

    # (c) A scrip flagged `scrip_expiring` and then sold on credit: its expiring row waits while
    # the sale is open; at payment it is `recovered` and the sale's row is `cleared`.
    made = await record(client, ws, issued_on="2026-11-10", expires_on="2026-12-20")
    flagged_key = f"scrip_expiring:scrip:{made['id']}"
    await snapshot(client, owner)
    assert (await _table(ws))[flagged_key][7] is None
    sale = await sell(client, ws, made, "125000", "122500", **OVERDUE)
    sale_key = f"{KIND}:scrip_sale:{sale['movements'][0]['id']}:INR"
    first = await snapshot(client, owner)
    assert sale_key in {i["key"] for i in first["items"]}
    rows = await _table(ws)
    assert rows[flagged_key][7] is None  # still open: deferred
    assert rows[sale_key][7] is None
    again = await snapshot(client, owner)
    assert again["recovered"] is not None
    assert (await _table(ws))[flagged_key][7] is None
    ok(await receive(client, ws, sale, "122500"))
    await snapshot(client, owner)
    rows = await _table(ws)
    assert (rows[flagged_key][7], rows[flagged_key][8]) == ("recovered", Decimal("125000"))
    assert (rows[sale_key][7], rows[sale_key][8]) == ("cleared", None)


async def test_ac5_permission_entity_tenant_and_government_view(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    owner = ws.headers()
    made = await sold(client, ws)
    movement = made["movements"][0]["id"]
    assert [i["subject"]["id"] for i in lines(await mar(client, owner))] == [movement]

    ops = await ws.add_member(Role.OPERATIONS)
    assert (await client.get(MAR, headers=ops)).status_code == 403

    # A member limited to one entity sees no scrip sale; the owner's snapshot still stores it.
    entities = ok(await client.get(ENTITIES, headers=owner))["items"]
    default = next(e for e in entities if e["is_default"])["id"]
    member = await _limited(client, ws, default, Role.FINANCE)
    assert lines(await mar(client, member)) == []
    await snapshot(client, owner)
    key = f"{KIND}:scrip_sale:{movement}:INR"
    assert key in await _table(ws)
    ok(await client.post(REFRESH, headers=member))
    rows = await _rows(ws, "SELECT item_key, resolution FROM money_at_risk_items")
    assert (key, None) in [tuple(r) for r in rows]

    # Another workspace shows and stores none of it.
    theirs = other_ws.headers()
    assert lines(await mar(client, theirs)) == []
    await snapshot(client, theirs)
    assert await _table(other_ws) == {}

    # Never "owed by the government".
    gov = ok(await client.get(GOV, headers=owner))
    dumped = str(gov)
    assert movement not in dumped
    assert made["number"] not in dumped
