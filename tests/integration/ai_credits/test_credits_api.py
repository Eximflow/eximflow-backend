"""AI credits for the workspace (#710): status for every member, the overview, the ledger pages,
permissions and tenant isolation."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.ai_credits import CreditEntryKind
from app.core.ai_usage import Meter
from app.core.constants import Role
from tests.integration.ai_credits.support import credit, grant
from tests.integration.ai_usage.support import new_key, record
from tests.integration.conftest import Workspace

pytestmark = pytest.mark.asyncio

D = Decimal
BASE = "/api/v1/billing/credits"


async def _get(
    client: httpx.AsyncClient, ws: Workspace, path: str = "", **kw: Any
) -> httpx.Response:
    headers = kw.pop("headers", None) or ws.headers()
    return await client.get(BASE + path, headers=headers, **kw)


async def test_status_for_viewer(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 100)
    viewer = await ws.add_member(Role.VIEWER)
    r = await _get(client, ws, "/status", headers=viewer)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "ok"
    assert D(body["balance"]) == D(100)
    assert D(body["cycle_credited"]) == D(100)
    assert body["cycle_started_at"] is not None
    assert body["open_request"] is None
    assert body["pauses_at_zero"] is False
    assert "cost_usd" not in r.text


async def test_status_not_metered(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await _get(client, ws, "/status")
    assert r.status_code == 200, r.text
    assert r.json() == {
        "state": "not_metered",
        "balance": None,
        "cycle_started_at": None,
        "cycle_credited": None,
        "open_request": None,
        "pauses_at_zero": False,
        "paused_reason": None,
    }


async def test_status_low_and_exhausted(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 100)
    await record(ws, Meter.AI_DRAFTS, 41, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    assert (await _get(client, ws, "/status")).json()["state"] == "low"
    await record(ws, Meter.AI_DRAFTS, 20, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    assert (await _get(client, ws, "/status")).json()["state"] == "exhausted"


async def test_overview_sums_match_ledger(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 100)
    await record(
        ws,
        Meter.DOCUMENT_PAGES_READ,
        10,
        new_key(Meter.DOCUMENT_PAGES_READ),
        feature="document_reading",
    )
    await record(ws, Meter.AI_DRAFTS, 5, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    await record(ws, Meter.ASSISTANT_QUESTIONS, 1, new_key(Meter.ASSISTANT_QUESTIONS))
    # 10 + 10 + 2 = 22 used so far; this one goes past zero: 78 funded, 12 unfunded.
    await record(
        ws,
        Meter.DOCUMENT_PAGES_READ,
        90,
        new_key(Meter.DOCUMENT_PAGES_READ),
        feature="document_reading",
    )
    r = await _get(client, ws)
    assert r.status_code == 200, r.text
    body = r.json()
    assert D(body["used_this_cycle"]) == D(112)
    assert D(body["unfunded_this_cycle"]) == D(12)
    assert D(body["balance"]) == D(0)
    assert body["state"] == "exhausted"
    meters = {m["meter"]: m for m in body["by_meter"]}
    assert D(meters["document_pages_read"]["credits"]) == D(100)
    assert D(meters["document_pages_read"]["quantity"]) == D(100)
    assert meters["document_pages_read"]["unit_label"] == "pages"
    assert D(meters["ai_drafts"]["credits"]) == D(10)
    assert [m["credits"] for m in body["by_meter"]] == sorted(
        (m["credits"] for m in body["by_meter"]), key=D, reverse=True
    )
    features = {f["feature"]: f for f in body["by_feature"]}
    assert D(features["document_reading"]["credits"]) == D(100)
    assert features["document_reading"]["name"] == "Document reading"
    assert D(features["other"]["credits"]) == D(2)
    assert features["other"]["name"] == "Other"
    assert sum(D(f["credits"]) for f in body["by_feature"]) == D(body["used_this_cycle"])
    assert sum(D(m["credits"]) for m in body["by_meter"]) == D(body["used_this_cycle"])
    assert len(body["rates"]) == 9
    pages = next(x for x in body["rates"] if x["meter"] == "document_pages_read")
    assert D(pages["credits_per_unit"]) == D(1)
    # The same usage as the ledger shows it.
    ledger = (await _get(client, ws, "/ledger", params={"kind": "usage"})).json()["items"]
    assert sum(-D(e["amount"]) + D(e["unfunded"]) for e in ledger) == D(body["used_this_cycle"])


async def test_overview_empty_cycle(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 50)
    body = (await _get(client, ws)).json()
    assert D(body["used_this_cycle"]) == D(0)
    assert D(body["unfunded_this_cycle"]) == D(0)
    assert body["by_meter"] == []
    assert body["by_feature"] == []


async def test_overview_has_no_internal_cost(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 50)
    await record(ws, Meter.AI_DRAFTS, 1, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    for path in ("", "/ledger", "/status"):
        text = (await _get(client, ws, path)).text.lower()
        assert "cost" not in text, path


async def test_ledger_pages_and_filters(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 100)
    for n in range(4):
        await credit(ws, CreditEntryKind.TOP_UP, 10 + n)
    await record(ws, Meter.AI_DRAFTS, 1, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    seen: list[str] = []
    cursor: str | None = None
    first: dict[str, Any] | None = None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        r = await _get(client, ws, "/ledger", params=params)
        assert r.status_code == 200, r.text
        page = r.json()
        first = first or page["items"][0]
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 6 == len(set(seen))
    # Newest first: the usage debit came last.
    assert first is not None
    assert first["kind"] == "usage"
    assert first["kind_label"] == "AI usage"
    assert D(first["amount"]) == D(-2)
    assert first["meter_name"] == "Drafts written with AI"
    assert first["feature_name"]
    assert first["unit_label"] == "drafts"
    top_ups = (await _get(client, ws, "/ledger", params={"kind": "top_up"})).json()["items"]
    assert len(top_ups) == 4
    assert {e["kind_label"] for e in top_ups} == {"Credits added"}
    assert (await _get(client, ws, "/ledger", params={"limit": 3})).json()["next_cursor"]
    assert (await _get(client, ws, "/ledger", params={"limit": 101})).status_code == 422
    assert (await _get(client, ws, "/ledger", params={"kind": "nope"})).status_code == 422


async def test_bad_cursor_400(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 10)
    for cursor in ("not-a-cursor", "W10"):
        r = await _get(client, ws, "/ledger", params={"cursor": cursor})
        assert r.status_code == 400, r.text


async def test_viewer_403_on_overview_and_ledger(client: httpx.AsyncClient, ws: Workspace) -> None:
    await grant(ws, 10)
    viewer = await ws.add_member(Role.VIEWER)
    assert (await _get(client, ws, headers=viewer)).status_code == 403
    assert (await _get(client, ws, "/ledger", headers=viewer)).status_code == 403
    assert (await _get(client, ws, "/status", headers=viewer)).status_code == 200


async def test_ledger_is_per_workspace(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    await grant(ws, 100, reason="Only for A")
    await record(ws, Meter.AI_DRAFTS, 3, new_key(Meter.AI_DRAFTS), feature="form_drafts")
    await grant(other_ws, 7)
    items = (await _get(client, other_ws, "/ledger")).json()["items"]
    assert len(items) == 1
    assert D(items[0]["amount"]) == D(7)
    overview = (await _get(client, other_ws)).json()
    assert D(overview["used_this_cycle"]) == D(0)
    assert overview["by_meter"] == []
    assert D(overview["balance"]) == D(7)


async def test_credit_overview_uses_one_posting_clock_across_cycles(
    client: httpx.AsyncClient,
    ws: Workspace,
) -> None:
    # The database wall clock can lag the app clock. Usage posted after a grant
    # must count in that cycle, even if an earlier cycle also contains usage.
    with clock.frozen_at(clock.now() + timedelta(minutes=5)):
        await grant(ws, 100)
        await record(ws, Meter.DOCUMENT_PAGES_READ, 3, new_key(Meter.DOCUMENT_PAGES_READ))
        first = (await _get(client, ws)).json()
        assert D(first["used_this_cycle"]) == D(3)
        clock.advance(timedelta(seconds=1))
        renewed = await grant(ws, 50, new_cycle=True)
        ledger = (await _get(client, ws, "/ledger")).json()["items"]
        assert ledger[0]["id"] == str(renewed.id)
        assert ledger[1]["kind"] == "usage"
        await record(ws, Meter.DOCUMENT_PAGES_READ, 7, new_key(Meter.DOCUMENT_PAGES_READ))
        second = (await _get(client, ws)).json()
        assert D(second["used_this_cycle"]) == D(7)
        assert D(second["balance"]) == D(140)
