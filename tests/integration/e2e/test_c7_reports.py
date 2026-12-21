"""C7 acceptance, AI off, over HTTP (SCOPE_OF_WORK §8 C7; CORE_PRODUCT_CHECKLIST §6 step 12;
ADRs 0109-0111). Synthetic data, created through the API.

The owner runs the P0 reports and exports them without Excel: order book, export register,
receivables ageing and realisation pending, each with filters and grouping, each exported to
XLSX through the export job (stored in RustFS, downloaded through the signed link) with its cells
checked. A viewer, who may not see costs or receivable amounts, gets none of them in the JSON or
in the files.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook

from app.clients.storage.s3 import S3Storage
from app.core import clock
from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.customs.conftest import sb_body
from tests.integration.e2e.support import rows as sql_rows
from tests.integration.reports.support import (
    API,
    EXPORTS,
    NOW,
    SHIP,
    cargo,
    fx,
    invoice,
    ok,
    order,
    party,
    product,
    report,
    run_export,
    sail,
    shipment,
    so_line,
    total,
)

COSTS = {"supplier", "unit_cost", "balance_cost", "margin_pct"}
AMOUNTS = {"outstanding", "outstanding_base", "invoice_value", "received", "realised"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


async def _xlsx(
    client: httpx.AsyncClient,
    ws: Workspace,
    s3: S3Storage,
    headers: dict[str, str],
    body: dict[str, Any],
) -> tuple[dict[str, Any], list[list[Any]], Any]:
    """Export a report to XLSX, run the job, download the file through the authenticated API."""
    job = await ok(
        await client.post(EXPORTS, json={**body, "format": "xlsx"}, headers=headers), 202
    )
    assert await run_export(ws, s3, job["id"]) == "ready"
    done = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=headers))
    assert done["download_url"] == f"/exports/{job['id']}/download"
    got = await client.get(API + done["download_url"], headers=headers)
    assert got.status_code == 200, got.text
    book = load_workbook(io.BytesIO(got.content))
    sheet = book.worksheets[0]
    return done, [list(r) for r in sheet.iter_rows(values_only=True)], sheet


def _col(header: list[Any], label: str) -> int:
    return header.index(label)


async def test_owner_runs_and_exports_the_p0_reports(
    client: httpx.AsyncClient, ws: Workspace, s3: S3Storage
) -> None:
    h = ws.headers()
    r = await client.put(f"{API}/ai/features/all", json={"enabled": False}, headers=h)
    assert r.status_code == 200, r.text

    # ------------------------------------------------------------ the trade, by hand
    alpha = await party(client, ws, "Alpha Chemie Synthetic GmbH", ["customer"])
    busan = await party(client, ws, "Busan Synthetic Co", ["customer"], country="KR")
    supplier = await party(client, ws, "Gujarat Solvents Synthetic", ["supplier"], country="IN")
    acetone = await product(client, ws)
    toluene = await product(client, ws, "Toluene (synthetic)", hs="29023000")
    so1 = await order(
        client,
        ws,
        alpha,
        [
            so_line(acetone, "1000", "12.4500", cost="9.1000", supplier_id=supplier),
            so_line(toluene, "2", "1500.0000", unit="TNE"),
        ],
        ship_by="2026-11-20",
    )
    so2 = await order(
        client, ws, busan, [so_line(acetone, "500", "3.0000")], currency="EUR", ship_by="2027-01-15"
    )
    sid = await shipment(client, ws, alpha, so_id=so1["id"])
    await cargo(client, ws, sid, so1["lines"][0]["id"], "1000", hs="29141100")
    await ok(
        await client.post(
            f"{SHIP}/{sid}/transport-documents",
            json={"number": "SYNBL0777", "on_board_date": "2026-10-18"},
            headers=h,
        ),
        201,
    )
    sb = await ok(
        await client.post(
            f"{API}/customs-declarations",
            json=sb_body(
                sid,
                number="7800777",
                declaration_date="2026-10-14",
                value="12450.00",
                exchange_rate="84.00",
                lines=[
                    {
                        "description": "Acetone, 160 kg drums",
                        "tariff_code": "29141100",
                        "quantity": "1000",
                        "quantity_unit": "KGM",
                        "value": "12450.00",
                        "data": {
                            "scheme_code": "19",
                            "rodtep": True,
                            "drawback_serial_no": "290101",
                        },
                    }
                ],
            ),
            headers=h,
        ),
        201,
    )
    await sail(client, ws, sid)
    inv1 = await invoice(
        client, ws, so1["id"], shipment_id=sid, issue_date="2026-10-15", payment_terms_days=30
    )
    inv2 = await invoice(client, ws, so2["id"], issue_date="2026-11-25", payment_terms_days=60)
    pay = await ok(
        await client.post(
            f"{API}/payments",
            json={
                "amount": "8000.00",
                "currency": "USD",
                "value_date": "2026-11-30",
                "bank_reference": "SYN-UTR-0777",
                "bank_charges": "25.00",
            },
            headers=h,
        ),
        201,
    )
    await ok(
        await client.post(
            f"{API}/payments/{pay['id']}/allocate",
            json={
                "lines": [{"invoice_id": inv1["id"], "amount": "8000.00", "bank_charges": "25.00"}]
            },
            headers=h,
        )
    )
    await fx(client, ws, "USD", "INR", "84.00", "2026-11-30")
    await fx(client, ws, "EUR", "INR", "90.00", "2026-11-29")

    # ------------------------------------------------------------ order book
    book = await report(client, h, "order-book", filters={"currency": "USD"}, group_by="customer")
    lines = {r["values"]["line_no"]: r["values"] for r in book["rows"]}
    assert set(lines) == {2}  # line 1 fully shipped, line 2 still open
    assert lines[2]["balance_value"] == "3000.00"
    assert total(book["groups"][0], "balance_value") == [("USD", "3000.00")]
    every = await report(client, h, "order-book")
    assert total(every["totals"], "balance_value_base") == [("INR", "387000.00")]
    done, sheet_rows, sheet = await _xlsx(
        client, ws, s3, h, {"report": "order-book", "group_by": "customer"}
    )
    header = sheet_rows[0]
    assert {"Supplier", "Unit cost", "Balance cost"} <= set(header)
    total_row = next(r for r in sheet_rows if str(r[0]).startswith("Total"))
    base = Decimal(str(total_row[_col(header, "Balance value (base)")]))
    assert base == Decimal("387000.00")
    assert done["row_count"] == 2

    # ------------------------------------------------------------ export register
    register = await report(
        client,
        h,
        "export-register",
        filters={"invoice_date": {"from": "2026-10-01", "to": "2026-10-31"}},
        group_by="destination_country",
    )
    [row] = register["rows"]
    values = row["values"]
    assert (values["declaration_number"], values["port"], values["hs_codes"]) == (
        "7800777",
        "INNSA1",
        "29141100",
    )
    assert (values["fob_value"], values["fob_base"], values["bl_number"]) == (
        "12450.0000",
        "1045800.0000",
        "SYNBL0777",
    )
    assert register["groups"][0]["key"] == "DE"
    _, sheet_rows, sheet = await _xlsx(
        client,
        ws,
        s3,
        h,
        {"report": "export-register", "filters": {"invoice_date": {"from": "2026-10-01"}}},
    )
    header = sheet_rows[0]
    assert "Shipping bill number" in header
    assert "e-BRC number" in header
    first = sheet_rows[1]
    assert first[_col(header, "Shipping bill number")] == sb["number"]
    fob = sheet.cell(row=2, column=_col(header, "FOB value") + 1)
    assert (fob.data_type, fob.number_format) == ("n", '#,##0.00 "USD"')
    assert sheet.cell(row=2, column=_col(header, "Invoice date") + 1).is_date

    # ------------------------------------------------------------ receivables ageing
    ageing = await report(
        client, h, "receivables-ageing", filters={"overdue_only": True}, group_by="customer"
    )
    [late] = ageing["rows"]
    assert (late["values"]["bucket"], late["values"]["outstanding_base"]) == ("1_30", "623700.00")
    _, sheet_rows, sheet = await _xlsx(
        client, ws, s3, h, {"report": "receivables-ageing", "group_by": "customer"}
    )
    header = sheet_rows[0]
    totals = next(r for r in sheet_rows if str(r[0]).startswith("Total"))
    assert Decimal(str(totals[_col(header, "Outstanding (base)")])) == Decimal("758700.00")
    eur_row = next(n for n, r in enumerate(sheet_rows) if r[_col(header, "Currency")] == "EUR")
    eur_cell = sheet.cell(row=eur_row + 1, column=_col(header, "Outstanding") + 1)
    assert eur_cell.number_format == '#,##0.00 "EUR"'

    # ------------------------------------------------------------ realisation pending
    pending = await report(client, h, "realisation-pending", group_by="progress")
    by_invoice = {r["values"]["invoice_ref"]: r["values"] for r in pending["rows"]}
    assert by_invoice[inv1["ref"]]["progress"] == "part_received"
    assert by_invoice[inv1["ref"]]["deadline"] == "2027-07-15"
    assert by_invoice[inv2["ref"]]["progress"] == "not_received"
    _, sheet_rows, sheet = await _xlsx(
        client,
        ws,
        s3,
        h,
        {"report": "realisation-pending", "filters": {"progress": ["part_received"]}},
    )
    header = sheet_rows[0]
    assert sheet_rows[1][_col(header, "Shipping bill number")] == "7800777"
    deadline = sheet.cell(row=2, column=_col(header, "Deadline") + 1)
    assert deadline.is_date
    assert deadline.value.date().isoformat() == "2027-07-15"

    # ------------------------------------------------------------ a viewer sees no costs or amounts
    viewer = await ws.add_member(Role.VIEWER)
    for key in ("order-book", "export-register", "receivables-ageing", "realisation-pending"):
        data = await report(client, viewer, key)
        keys = {c["key"] for c in data["columns"]}
        assert not (COSTS | AMOUNTS) & keys, (key, (COSTS | AMOUNTS) & keys)
        for r in data["rows"]:
            assert not (COSTS | AMOUNTS) & set(r["values"]), key
        _, sheet_rows, _ = await _xlsx(client, ws, s3, viewer, {"report": key})
        assert not {"Supplier", "Unit cost", "Balance cost", "Outstanding", "Invoice value"} & set(
            sheet_rows[0]
        ), key

    # ------------------------------------------------------------ AI off, isolated
    assert (await sql_rows(ws, "SELECT count(*) FROM ai_runs"))[0][0] == 0
