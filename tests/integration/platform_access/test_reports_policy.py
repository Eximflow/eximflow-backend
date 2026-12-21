"""Reports and report exports under custom roles (ADR 0145, 0111): the order book loses exactly
the hidden class (cost, margin or supplier) in data, catalogue, filters, grouping and files, and
an export job walks the report with the requester's *current* field policy."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import get_object_storage, get_queue
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.platform_access.support import (
    assign,
    create_role,
    member_id,
    member_with_role,
)
from tests.integration.reports.support import (
    API,
    EXPORTS,
    REPORTS,
    book_data,
    export_file,
    ok,
    report,
    run_export,
)

KEY = "order-book"
COSTS = {"supplier", "unit_cost", "balance_cost", "margin_pct"}
SALES = ["tenant:read", "master:read", "trade:read", "trade:write", "documents:write"]


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def app(app: FastAPI, storage: FakeStorage) -> FastAPI:
    queue = FakeTaskQueue()
    app.dependency_overrides[get_queue] = lambda: queue
    app.dependency_overrides[get_object_storage] = lambda: storage
    return app


async def _role(client: httpx.AsyncClient, ws: Workspace, *rules: dict[str, Any]) -> dict[str, Any]:
    return await create_role(
        client, ws, {"name": "Report reader", "permissions": SALES, "hidden_fields": list(rules)}
    )


@pytest.mark.parametrize(
    ("rule", "gone"),
    [
        ({"field_class": "margin"}, {"margin_pct"}),
        ({"field_class": "cost", "resource": "sales_order"}, {"unit_cost", "balance_cost"}),
        ({"field_class": "supplier"}, {"supplier"}),
        ({"field_class": "cost", "resource": "quotation"}, set()),
    ],
)
async def test_the_order_book_hides_exactly_the_hidden_class(
    client: httpx.AsyncClient, ws: Workspace, rule: dict[str, Any], gone: set[str]
) -> None:
    book = await book_data(client, ws)
    who = await member_with_role(client, ws, await _role(client, ws, rule))
    data = await report(client, who, KEY)
    keys = {c["key"] for c in data["columns"]}
    assert keys & COSTS == COSTS - gone
    for row in data["rows"]:
        assert not set(row["values"]) & gone
    catalogue = await ok(await client.get(REPORTS, headers=who))
    definition = next(i for i in catalogue["items"] if i["key"] == KEY)
    assert {c["key"] for c in definition["columns"]} & COSTS == COSTS - gone
    by_supplier = await client.get(f"{REPORTS}/{KEY}", params={"group_by": "supplier"}, headers=who)
    assert by_supplier.status_code == (422 if "supplier" in gone else 200), by_supplier.text
    if "margin_pct" in gone:
        r = await client.get(f"{REPORTS}/{KEY}", params={"sort": "margin_pct"}, headers=who)
        assert r.status_code == 422
    assert book.supplier


async def test_report_exports_follow_the_requesters_current_custom_role(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    margin_blind = await _role(client, ws, {"field_class": "margin"})
    who = await member_with_role(client, ws, margin_blind)
    refused = await client.post(
        EXPORTS,
        json={"report": KEY, "format": "csv", "columns": ["order_ref", "margin_pct"]},
        headers=who,
    )
    assert refused.status_code == 422, refused.text
    # A salesperson exports with margins; their role changes before the file is written.
    seller = await ws.add_member(Role.SALES)
    job = await ok(
        await client.post(EXPORTS, json={"report": KEY, "format": "csv"}, headers=seller), 202
    )
    assert "margin_pct" in job["columns"]
    member = await member_id(client, ws, seller)
    assert (await assign(client, ws, member, margin_blind["id"])).status_code == 200
    assert await run_export(ws, storage, job["id"]) == "ready"
    content = (await export_file(ws, storage, job["id"], ".csv")).decode("utf-8-sig")
    header = content.splitlines()[0]
    assert "Margin" not in header
    assert "Unit cost" in header
    # The worker removes restricted columns from both metadata and the file.
    ready = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=seller))
    assert "margin_pct" not in ready["columns"]
    assert ready["download_url"] == f"/exports/{job['id']}/download"
    download = await client.get(API + ready["download_url"], headers=seller)
    assert download.status_code == 200
    assert download.content.decode("utf-8-sig") == content
    assert (await client.get(API + ready["download_url"], headers=who)).status_code == 404
