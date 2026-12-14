"""India job work through the API (#485, ADR 0414 Amendment 1): in an India workspace each issue
gets the CGST s.143 return period (365 days for inputs, 1095 for capital goods) with its two
reminder timers and the job-work challan as the required document; moulds, dies, jigs, fixtures
and tools get no deadline; an entity outside India gets none of it. Synthetic data only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.constants import Role
from tests.integration.buying.support import NOW, TODAY, ok, problem, product
from tests.integration.buying.test_job_work_api import (
    JW,
    World,
    _timers,
    create,
    issue,
    order_body,
    sent,
    w,
)
from tests.integration.conftest import Workspace
from tests.integration.masters.support import dubai_entity

__all__ = ["w"]

TOOLS_LABEL = "Moulds, dies, jigs, fixtures and tools"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def due_back(issued_on: date, days: int) -> date:
    return issued_on + timedelta(days=days)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC)


def _body(product_id: str, goods_class: str, qty: str = "1", unit: str = "PCE") -> dict[str, Any]:
    return {
        "product_id": product_id,
        "quantity": qty,
        "unit": unit,
        "goods_class": goods_class,
        "issued_on": TODAY.isoformat(),
        "dispatch_ref": "JWC/26/0007",
    }


async def _mould(client: httpx.AsyncClient, ws: Workspace) -> str:
    return await product(
        client, ws, "Injection mould (synthetic)", unit="PCE", bag_kg=None, drum_kg=None
    )


def _issue_of(order: dict[str, Any], goods_class: str) -> dict[str, Any]:
    (found,) = [i for i in order["issues"] if i["goods_class"] == goods_class]
    return dict(found)


# ---------------------------------------------------------------- AC3: India periods


async def test_ac3_india_inputs_and_capital_goods_get_their_periods(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    order, inputs, _ = await sent(client, ws, w, "100")
    assert inputs["goods_class"] == "input"
    due_inputs = due_back(TODAY, 365)
    assert inputs["due_back_on"] == due_inputs.isoformat()
    assert order["required_documents"] == ["JOB_WORK_CHALLAN"]

    machine = await product(
        client, ws, "Stenter frame (synthetic)", unit="PCE", bag_kg=None, drum_kg=None
    )
    order = await issue(client, ws, order, _body(machine, "capital_goods"))
    capital = _issue_of(order, "capital_goods")
    due_capital = due_back(TODAY, 1095)
    assert capital["due_back_on"] == due_capital.isoformat()
    assert order["required_documents"] == ["JOB_WORK_CHALLAN"]

    timers = await _timers(ws, order["id"])
    by_issue: dict[str, list[datetime]] = {}
    for t in timers:
        by_issue.setdefault(t.payload["issue_id"], []).append(t.due_at)
    assert sorted(by_issue[inputs["id"]]) == [
        _midnight(due_inputs - timedelta(days=30)),
        _midnight(due_inputs),
    ]
    assert sorted(by_issue[capital["id"]]) == [
        _midnight(due_capital - timedelta(days=30)),
        _midnight(due_capital),
    ]
    assert len(timers) == 4


async def test_ac3_tools_have_no_deadline(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    mould = await _mould(client, ws)
    order = await create(client, ws, w)
    r = await client.post(
        f"{JW}/{order['id']}/issues", json=_body(mould, "tools"), headers=ws.headers()
    )
    order = ok(r, 201)
    tools = _issue_of(order, "tools")
    assert tools["goods_class_label"] == TOOLS_LABEL
    assert tools["due_back_on"] is None
    assert order["required_documents"] == ["JOB_WORK_CHALLAN"]
    assert await _timers(ws, order["id"]) == []

    # The same order may mix inputs and tools: each issue gets its own due date.
    grey = {**_body(w.grey, "input", "10", "KGM")}
    order = await issue(client, ws, order, grey)
    assert _issue_of(order, "input")["due_back_on"] == due_back(TODAY, 365).isoformat()
    assert _issue_of(order, "tools")["due_back_on"] is None
    timers = await _timers(ws, order["id"])
    assert {t.payload["issue_id"] for t in timers} == {_issue_of(order, "input")["id"]}


async def test_ac3_an_entity_outside_india_gets_none(
    client: httpx.AsyncClient, ws: Workspace, w: World
) -> None:
    dxb = await dubai_entity(client, ws)
    headers = {**ws.headers(), "X-Entity-Id": dxb["id"]}
    order = ok(await client.post(JW, json=order_body(w), headers=headers), 201)
    assert order["entity_id"] == dxb["id"]
    mould = await _mould(client, ws)
    for goods_class, product_id, qty, unit in (
        ("input", w.grey, "10", "KGM"),
        ("capital_goods", mould, "1", "PCE"),
        ("tools", mould, "1", "PCE"),
    ):
        r = await client.post(
            f"{JW}/{order['id']}/issues",
            json=_body(product_id, goods_class, qty, unit),
            headers=headers,
        )
        order = ok(r, 201)
    assert [i["due_back_on"] for i in order["issues"]] == [None, None, None]
    assert order["required_documents"] == []
    assert await _timers(ws, order["id"]) == []


# ---------------------------------------------------------------- AC4: unchanged guards


async def test_ac4_permissions_isolation_and_bad_class(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, w: World
) -> None:
    mould = await _mould(client, ws)
    order = await create(client, ws, w)
    url = f"{JW}/{order['id']}/issues"

    viewer = await ws.add_member(Role.VIEWER)
    problem(await client.post(url, json=_body(mould, "tools"), headers=viewer), 403)

    them = other_ws.headers()
    problem(await client.get(f"{JW}/{order['id']}", headers=them), 404)
    problem(await client.post(url, json=_body(mould, "tools"), headers=them), 404)

    problem(await client.post(url, json=_body(mould, "moulds"), headers=ws.headers()), 422)

    still = ok(await client.get(f"{JW}/{order['id']}", headers=ws.headers()))
    assert still["issues"] == []
