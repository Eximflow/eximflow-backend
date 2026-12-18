"""Report exports on the existing export job (ADR 0111): typed XLSX cells (numbers with currency
formats, dates as dates, subtotals and totals, the About sheet), CSV rows, a PDF through the
document renderer, validation as the requester sees the report, the requester's current role at
job time, and a download refused while the file holds columns the caller may not see."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import text

from app.clients.pdf.base import PdfRenderer
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import ActorType, Role
from app.core.record_constants import EXPORT_TASK
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.reports.support import (
    EXPORTS,
    NOW,
    book_data,
    export_file,
    fx,
    ok,
    party,
    report,
    run_export,
    shipment,
)

pytestmark = pytest.mark.asyncio
COSTS = {"supplier", "unit_cost", "balance_cost", "margin_pct"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def _sheet(data: bytes) -> tuple[list[list[Any]], Any, dict[str, list[str]]]:
    book = load_workbook(io.BytesIO(data))
    sheet = book.worksheets[0]
    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    about: dict[str, list[str]] = {}
    for label, value in book["About"].iter_rows(values_only=True):
        about.setdefault(str(label or ""), []).append(str(value))
    return rows, sheet, about


async def _export(
    client: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any], status: int = 202
) -> dict[str, Any]:
    return await ok(await client.post(EXPORTS, json=body, headers=headers), status)


async def test_xlsx_report_export_has_typed_cells_subtotals_and_about(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    book = await book_data(client, ws)
    await fx(client, ws, "USD", "INR", "84.00", "2026-11-30")
    job = await _export(
        client,
        ws.headers(),
        {
            "report": "order-book",
            "format": "xlsx",
            "filters": {"late_only": False, "currency": "USD"},
            "group_by": "customer",
            "sort": "-balance_value",
        },
    )
    assert (job["resource"], job["report"], job["resource_label"]) == (
        "report",
        "order-book",
        "Order book",
    )
    assert (job["group_by"], job["sort"]) == ("customer", "-balance_value")
    assert job["filters"] == {"currency": "USD"}
    assert set(job["columns"]) >= COSTS
    [task] = [t for t in queue.enqueued if t.task == EXPORT_TASK]
    assert task.payload == {"export_id": job["id"]}
    assert await run_export(ws, storage, job["id"]) == "ready"
    got = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=ws.headers()))
    assert got["status"] == "ready"
    assert got["row_count"] == 2
    assert got["download_url"]
    assert got["file_name"].startswith("order-book-")
    assert got["file_name"].endswith(".xlsx")
    rows, sheet, about = _sheet(await export_file(ws, storage, job["id"], ".xlsx"))
    header = rows[0]
    assert header[:3] == ["Order", "Customer", "Customer PO"]
    col = {name: n for n, name in enumerate(header)}
    assert rows[1][0].startswith("Alpha Chemie Synthetic GmbH")  # group heading
    first, second = rows[2], rows[3]
    assert first[col["Order"]] == book.so1["ref"]
    # Numbers are numbers, with the currency in the number format; dates are dates.
    assert Decimal(str(first[col["Balance value"]])) == Decimal("2250.00")
    assert Decimal(str(second[col["Balance value"]])) == Decimal("1500.00")
    value_cell = sheet.cell(row=3, column=col["Balance value"] + 1)
    assert value_cell.data_type == "n"
    assert value_cell.number_format == '#,##0.00 "USD"'
    base_cell = sheet.cell(row=3, column=col["Balance value (base)"] + 1)
    assert base_cell.number_format == '#,##0.00 "INR"'
    assert Decimal(str(base_cell.value)) == Decimal("189000.00")
    qty_cell = sheet.cell(row=3, column=col["Balance"] + 1)
    assert qty_cell.number_format == '#,##0.0 "TNE"'
    date_cell = sheet.cell(row=3, column=col["Ship by"] + 1)
    assert date_cell.is_date
    assert date_cell.value.date() == date(2026, 11, 20)
    assert first[col["Days late"]] == 11
    # Subtotal then total, with the count and exact sums.
    subtotal = rows[4]
    assert subtotal[0] == "Subtotal (2)"
    assert Decimal(str(subtotal[col["Balance value"]])) == Decimal("3750.00")
    assert Decimal(str(subtotal[col["Balance cost"]])) == Decimal("1080.00")
    total_row = next(r for r in rows if r[0] == "Total (2)")
    assert Decimal(str(total_row[col["Balance value (base)"]])) == Decimal("315000.00")
    assert about["Report"] == ["Order book"]
    assert about["As of"] == ["2026-12-01"]
    assert about["Base currency"] == ["INR"]
    assert about["Filters"] == ["Currency: USD"]
    assert about["Grouped by"] == ["Customer"]
    assert about["Sorted by"] == ["Balance value ↓"]
    assert about["Exchange rates used"] == ["1 USD = 84.00000000 INR (2026-11-30, bank)"]
    # The requester is told it is ready.
    notices = await ok(await client.get("/api/v1/notifications", headers=ws.headers()))
    assert ("export_ready", "Order book: 2 rows") in {
        (n["kind"], n["body"]) for n in notices["items"]
    }


async def test_csv_and_pdf_report_exports(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, pdf: PdfRenderer
) -> None:
    book = await book_data(client, ws)
    job = await _export(
        client, ws.headers(), {"report": "order-book", "format": "csv", "group_by": "currency"}
    )
    await run_export(ws, storage, job["id"])
    lines = list(
        csv.reader(
            io.StringIO((await export_file(ws, storage, job["id"], ".csv")).decode("utf-8-sig"))
        )
    )
    assert lines[0][:2] == ["Currency", "Order"]
    assert lines[0].count("Currency") == 1
    assert all(len(row) == len(lines[0]) for row in lines)
    assert len(lines) == 4  # header + 3 rows, no totals in CSV
    eur = next(line for line in lines if line[1] == book.so2["ref"])
    assert eur[0] == "EUR"
    header = lines[0]
    assert eur[header.index("Balance value")] == "1500.00"
    assert eur[header.index("Ship by")] == "2026-12-31"
    job = await _export(client, ws.headers(), {"report": "order-book", "format": "pdf"})
    assert await run_export(ws, storage, job["id"], pdf) == "ready"
    got = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=ws.headers()))
    extension = ".pdf" if got["file_name"].endswith(".pdf") else ".html"
    data = await export_file(ws, storage, job["id"], extension)
    if extension == ".pdf":
        assert data.startswith(b"%PDF-")
    else:
        html = data.decode()
        assert "<h1>Order book</h1>" in html
        assert book.so1["ref"] in html
        assert "2,250.00 USD" in html
        assert "Total (3)" in html


async def test_viewer_files_never_hold_cost_or_amount_columns(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    viewer = await ws.add_member(Role.VIEWER)
    job = await _export(client, viewer, {"report": "order-book", "format": "xlsx"})
    assert not COSTS & set(job["columns"])
    await run_export(ws, storage, job["id"])
    rows, _, _ = _sheet(await export_file(ws, storage, job["id"], ".xlsx"))
    assert not {"Supplier", "Unit cost", "Balance cost", "Margin %"} & set(rows[0])
    asked = await client.post(
        EXPORTS,
        json={"report": "order-book", "columns": ["order_ref", "unit_cost"]},
        headers=viewer,
    )
    assert asked.status_code == 422
    assert asked.json()["details"]["unknown"] == ["unit_cost"]
    for body in (
        {"report": "order-book", "group_by": "supplier"},
        {"report": "order-book", "sort": "balance_cost"},
        {"report": "order-book", "filters": {"supplier_id": str(ws.owner_id)}},
    ):
        assert (await client.post(EXPORTS, json=body, headers=viewer)).status_code == 422, body
    ageing = await _export(client, viewer, {"report": "receivables-ageing", "format": "csv"})
    assert "outstanding" not in ageing["columns"]
    assert "bucket" in ageing["columns"]


async def _member(ws: Workspace, headers: dict[str, str], sql: str, **params: Any) -> None:
    """Change the membership of the member behind `headers` (role or status) directly."""
    email = headers["Authorization"].rsplit(":", 1)[1] + "@example.test"
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        await s.execute(
            text(
                f"UPDATE memberships SET {sql} "
                "WHERE user_id = (SELECT id FROM users WHERE email = :email)"
            ),
            {"email": email, **params},
        )


async def test_the_job_uses_the_requesters_current_role_and_downloads_are_rechecked(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    ops = await ws.add_member(Role.OPERATIONS)
    job = await _export(client, ops, {"report": "order-book", "format": "xlsx"})
    assert set(job["columns"]) >= COSTS
    # The role becomes viewer before the job runs: the cost columns are left out of the file.
    await _member(ws, ops, "role = :r", r=Role.VIEWER.value)
    assert await run_export(ws, storage, job["id"]) == "ready"
    rows, _, _ = _sheet(await export_file(ws, storage, job["id"], ".xlsx"))
    assert "Order" in rows[0]
    assert not {"Supplier", "Unit cost", "Balance cost", "Margin %"} & set(rows[0])
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as session:
        changes = (
            await session.execute(
                text(
                    "SELECT changes FROM audit_log WHERE subject_type = 'export' "
                    "AND subject_id = :id AND action = 'update'"
                ),
                {"id": job["id"]},
            )
        ).scalar_one()
    assert changes["columns_left_out"]["to"] == [
        "supplier",
        "unit_cost",
        "balance_cost",
        "margin_pct",
    ]
    # A finished file with cost columns isn't handed to a requester who may no longer see them.
    finance = await ws.add_member(Role.FINANCE)
    costly = await _export(client, finance, {"report": "order-book", "format": "csv"})
    await run_export(ws, storage, costly["id"])
    assert (await client.get(f"{EXPORTS}/{costly['id']}", headers=finance)).status_code == 200
    link = (await client.get(f"{EXPORTS}/{costly['id']}", headers=finance)).json()["download_url"]
    assert link == f"/exports/{costly['id']}/download"
    path = f"{EXPORTS}/{costly['id']}/download"
    before = await client.get(path, headers=finance)
    assert before.status_code == 200
    assert before.content
    assert "no-store" in before.headers["cache-control"]
    await _member(ws, finance, "role = :r", r=Role.VIEWER.value)
    assert (await client.get(path, headers=finance)).status_code == 403
    refused = await client.get(f"{EXPORTS}/{costly['id']}", headers=finance)
    assert refused.status_code == 403
    assert refused.json()["details"]["code"] == "costs_hidden"


async def test_a_requester_who_left_gets_no_file(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    ops = await ws.add_member(Role.OPERATIONS)
    job = await _export(client, ops, {"report": "order-book"})
    await _member(ws, ops, "status = 'disabled'")
    assert await run_export(ws, storage, job["id"]) == "failed"
    got = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=ws.headers()))
    assert got["status"] == "failed"
    assert "can no longer run this report" in got["error"]
    assert got["download_url"] is None


async def test_report_export_validation(client: httpx.AsyncClient, ws: Workspace) -> None:
    await book_data(client, ws)
    h = ws.headers()
    for body, status in (
        ({"report": "order-book", "filters": {"planet": "mars"}}, 422),
        ({"report": "order-book", "group_by": "planet"}, 422),
        ({"report": "order-book", "columns": ["nope"]}, 422),
        ({"report": "order-book", "resource": "parties"}, 422),
        ({"report": "profit-and-loss"}, 422),
        ({"resource": "parties", "format": "pdf"}, 422),
        ({"resource": "parties", "group_by": "country"}, 422),
        ({"resource": "report"}, 422),
        ({}, 422),
    ):
        r = await client.post(EXPORTS, json=body, headers=h)
        assert r.status_code == status, (body, r.text)
    other = await client.post(EXPORTS, json={"report": "realisation-pending"}, headers=h)
    assert other.status_code == 202  # an Indian workspace has it


async def test_pdf_row_limit(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await book_data(client, ws)
    from app.services import export_service

    monkeypatch.setattr(export_service, "REPORT_PDF_MAX_ROWS", 2)
    r = await client.post(
        EXPORTS, json={"report": "order-book", "format": "pdf"}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"] == {"code": "too_many_rows", "rows": 3, "limit": 2}
    assert (
        await client.post(
            EXPORTS, json={"report": "order-book", "format": "xlsx"}, headers=ws.headers()
        )
    ).status_code == 202


async def test_report_exports_are_private_and_isolated(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    ops = await ws.add_member(Role.OPERATIONS)
    job = await _export(client, ops, {"report": "order-book"})
    await run_export(ws, storage, job["id"])
    other_ops = await ws.add_member(Role.OPERATIONS)
    assert (await client.get(f"{EXPORTS}/{job['id']}", headers=other_ops)).status_code == 404
    assert (
        await client.get(f"{EXPORTS}/{job['id']}", headers=other_ws.headers())
    ).status_code == 404
    history = await ok(await client.get(EXPORTS, headers=ops))
    assert [(e["id"], e["report"]) for e in history["items"]] == [(job["id"], "order-book")]


async def test_pending_documents_grouped_csv_matches_the_report(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    buyer = await party(client, ws, "Synthetic buyer", ["customer"])
    await shipment(
        client, ws, buyer, payment_method="lc_sight", incoterm="CIF", etd="2026-12-20T06:00:00Z"
    )
    view = await report(client, ws.headers(), "pending-documents", group_by="shipment")
    group = view["groups"][0]
    assert group["count"] >= 2
    job = await _export(
        client,
        ws.headers(),
        {"report": "pending-documents", "group_by": "shipment", "format": "csv"},
    )
    assert await run_export(ws, storage, job["id"]) == "ready"
    data = await export_file(ws, storage, job["id"], ".csv")
    header, *rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert header[0] == "Shipment"
    assert header.count("Shipment") == 1
    assert len(rows) == group["count"]
    assert {row[0] for row in rows} == {group["label"]}
    assert all(len(row) == len(header) for row in rows)


async def test_report_retention_bounds_downloads_even_if_cleanup_is_late(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    import uuid
    from datetime import datetime, timedelta

    from app.repositories.export import ExportRepository
    from app.services.export_service import expire_export

    job = await _export(client, ws.headers(), {"report": "pending-documents", "format": "csv"})
    assert await run_export(ws, storage, job["id"]) == "ready"
    path = f"{EXPORTS}/{job['id']}"
    deadline = NOW + timedelta(days=7)
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    key = f"exports/{job['id']}.csv"
    with clock.frozen_at(deadline - timedelta(seconds=1)):
        result = await ok(await client.get(path, headers=ws.headers()))
        assert result["status"] == "ready"
        assert datetime.fromisoformat(result["expires_at"]) == deadline
        assert datetime.fromisoformat(result["download_expires_at"]) == deadline
        assert result["download_url"].endswith("/download")
        assert await storage.get(ctx, key)
        assert (await client.get(path, headers=other_ws.headers())).status_code == 404

    # Reads must respect retention independently of the timer and leave its object for cleanup.
    for offset in (0, 1):
        with clock.frozen_at(deadline + timedelta(seconds=offset)):
            result = await ok(await client.get(path, headers=ws.headers()))
            assert result["status"] == "expired"
            assert result["download_url"] is result["download_expires_at"] is None
            history = await ok(await client.get(EXPORTS, headers=ws.headers()))
            assert [(r["id"], r["status"]) for r in history["items"]] == [(job["id"], "expired")]
            assert (await client.get(path, headers=other_ws.headers())).status_code == 404
            assert await storage.list_keys(ctx, "exports/") == [key]

    with clock.frozen_at(deadline + timedelta(seconds=2)):
        for _ in range(2):
            async with tenant_session(ctx, ws.sessions) as session:
                status = await expire_export(
                    ctx, ExportRepository(session), storage, uuid.UUID(job["id"])
                )
                assert status == "expired"
        assert await storage.list_keys(ctx, "exports/") == []
        result = await ok(await client.get(path, headers=ws.headers()))
        assert result["status"] == "expired"
        assert result["download_url"] is None
