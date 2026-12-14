"""The licence obligations report (RPT-14, #314, ADR 0394) on the real database, built through the
licence API: obligation required, fulfilled and left in the base currency, percent fulfilled,
deadline and status equal to the licence ledger's own values, pack gating (only workspaces whose
pack defines duty-relief programmes), filters and groups with totals, the XLSX export, tenant
isolation and a statement count that doesn't grow with the rows. Synthetic data."""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock, copy
from app.core.constants import Role
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.reports.support import (
    API,
    EXPORTS,
    NOW,
    counting,
    every_row,
    export_file,
    fx,
    ok,
    report,
    run_export,
    total,
)

pytestmark = pytest.mark.asyncio
LICENCES = f"{API}/licences"
AA, EPCG = "ADVANCE_AUTHORISATION", "EPCG"
AMOUNTS = {"eo_required_base", "eo_fulfilled_base", "eo_balance_base"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


async def _licence(
    client: httpx.AsyncClient,
    ws: Workspace,
    *,
    programme: str = AA,
    number: str | None = None,
    currency: str = "INR",
    required: str = "1000000.00",
    due: str = "2028-03-31",
    issued: str = "2026-10-01",
) -> dict[str, Any]:
    body = {
        "number": number or f"SYN{uuid.uuid4().int % 10**9:09d}",
        "programme_code": programme,
        "issued_on": issued,
        "import_valid_until": "2027-09-30",
        "eo_due_on": due,
        "currency": currency,
        "duty_saved": "42000.00",
        "eo_required_value": required,
        "items": [
            {
                "description": "Sorbitol 70%",
                "hs_code": "29054400",
                "unit": "KGM",
                "allowed_quantity": "10000",
                "allowed_value": "12000.00",
            }
        ],
    }
    return await ok(await client.post(LICENCES, json=body, headers=ws.headers()), 201)


async def _export(
    client: httpx.AsyncClient, ws: Workspace, lic: dict[str, Any], value: str, ref: str
) -> dict[str, Any]:
    """An export line discharging the obligation; returns the licence after it."""
    body = {
        "kind": "export",
        "document_ref": ref,
        "document_date": "2026-11-20",
        "line_no": 1,
        "value": value,
    }
    return await ok(
        await client.post(
            f"{LICENCES}/{lic['id']}/links",
            json=body,
            headers={**ws.headers(), "If-Match": f'W/"{lic["version"]}"'},
        ),
        201,
    )


@dataclass(frozen=True)
class Ledger:
    aa: dict[str, Any]
    usd: dict[str, Any]
    epcg: dict[str, Any]
    closing: dict[str, Any]


async def _ledger(client: httpx.AsyncClient, ws: Workspace) -> Ledger:
    """AA 1,000,000 INR with 400,000 discharged (two lines); AA 50,000 USD with 10,000
    discharged; EPCG 600,000 INR untouched; EPCG 200,000 INR with closure applied."""
    await fx(client, ws, "USD", "INR", "84.00", "2026-11-30")
    aa = await _licence(client, ws, number="SYN-AA-0312", due="2027-06-30")
    aa = await _export(client, ws, aa, "250000.00", "SB-1000001")
    aa = await _export(client, ws, aa, "150000.00", "SB-1000002")
    usd = await _licence(
        client, ws, number="SYN-AA-USD", currency="USD", required="50000.00", due="2027-03-31"
    )
    usd = await _export(client, ws, usd, "10000.00", "SB-1000003")
    epcg = await _licence(
        client, ws, programme=EPCG, number="SYN-EPCG-1", required="600000.00", due="2032-09-30"
    )
    closing = await _licence(
        client, ws, programme=EPCG, number="SYN-EPCG-2", required="200000.00", due="2031-01-31"
    )
    closing = await ok(
        await client.post(
            f"{LICENCES}/{closing['id']}/transitions",
            json={"to": "closure_applied", "reference": "EODC-APP-77", "on": "2026-11-25"},
            headers={**ws.headers(), "If-Match": f'W/"{closing["version"]}"'},
        )
    )
    return Ledger(aa, usd, epcg, closing)


def _by_licence(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["values"]["licence"]: r["values"] for r in data["rows"]}


def _codes(column: dict[str, Any]) -> set[str]:
    return {o["code"] for o in column["options"]}


def _numbers(data: dict[str, Any]) -> list[str]:
    return [r["values"]["licence"] for r in data["rows"]]


async def test_ac1_values_match_ledger(client: httpx.AsyncClient, ws: Workspace) -> None:
    led = await _ledger(client, ws)
    h = ws.headers()
    items = {
        i["key"]: i for i in (await ok(await client.get(f"{API}/reports", headers=h)))["items"]
    }
    lic = items["licences"]
    assert lic["screen"] == "RPT-14"
    assert [c["key"] for c in lic["columns"]] == [
        "licence",
        "type",
        "issued",
        "eo_required_base",
        "eo_fulfilled_base",
        "eo_balance_base",
        "fulfilled",
        "eo_deadline",
        "status",
    ]
    # The type options are the pack's own licence programmes (IN), not every pack's.
    type_column = next(c for c in lic["columns"] if c["key"] == "type")
    assert _codes(type_column) == {AA, EPCG, "EOU_SEZ"}
    assert {f["key"] for f in lic["filters"]} == {"type", "status", "eo_deadline", "q"}
    assert {g["key"] for g in lic["group_by"]} == {"type", "status"}

    data = await report(client, h, "licences")
    rows = _by_licence(data)
    aa = rows["SYN-AA-0312"]
    assert aa["type"] == AA
    assert aa["issued"] == "2026-10-01"
    assert aa["eo_required_base"] == "1000000.00"
    assert aa["eo_fulfilled_base"] == "400000.00"
    assert aa["eo_balance_base"] == "600000.00"
    assert aa["fulfilled"] == "40.00"
    assert (aa["eo_deadline"], aa["status"]) == ("2027-06-30", "active")
    # Equal to the ledger's own detail values for every licence.
    for record in (led.aa, led.usd, led.epcg, led.closing):
        detail = await ok(await client.get(f"{LICENCES}/{record['id']}", headers=h))
        row = rows[detail["number"]]
        assert row["eo_deadline"] == detail["eo_due_on"]
        assert row["status"] == detail["status"]
        assert row["type"] == detail["programme_code"]
        required = Decimal(detail["eo_required_value"])
        fulfilled = Decimal(detail["eo_fulfilled_value"])
        expected = (fulfilled * 100 / required).quantize(Decimal("0.01"))
        assert Decimal(row["fulfilled"]) == expected, detail["number"]
        if detail["currency"] == "INR":
            assert Decimal(row["eo_fulfilled_base"]) == fulfilled
            assert Decimal(row["eo_balance_base"]) == required - fulfilled
    # A licence in another currency converts at the report rate.
    usd = rows["SYN-AA-USD"]
    assert (usd["eo_required_base"], usd["eo_fulfilled_base"]) == ("4200000.00", "840000.00")
    assert (usd["eo_balance_base"], usd["fulfilled"]) == ("3360000.00", "20.00")
    assert rows["SYN-EPCG-1"]["fulfilled"] == "0.00"
    assert rows["SYN-EPCG-2"]["status"] == "closure_applied"
    # Default order: obligation deadline first.
    assert _numbers(data) == ["SYN-AA-USD", "SYN-AA-0312", "SYN-EPCG-2", "SYN-EPCG-1"]
    assert total(data["totals"], "eo_balance_base") == [("INR", "4760000.00")]
    # An over-fulfilled licence has nothing left (never negative) and shows above 100%.
    over = await _licence(client, ws, number="SYN-AA-OVER", required="100000.00", due="2029-01-31")
    await _export(client, ws, over, "120000.00", "SB-1000009")
    row = _by_licence(await report(client, h, "licences"))["SYN-AA-OVER"]
    assert (row["eo_balance_base"], row["fulfilled"], row["status"]) == (
        "0.00",
        "120.00",
        "obligation_fulfilled",
    )
    # Archived licences are not obligations any more.
    spare = await _licence(client, ws, number="SYN-AA-SPARE")
    r = await client.delete(
        f"{LICENCES}/{spare['id']}", headers={**h, "If-Match": f'W/"{spare["version"]}"'}
    )
    assert r.status_code == 204, r.text
    assert "SYN-AA-SPARE" not in _by_licence(await report(client, h, "licences"))
    # Trade readers without finance read see the licences but no amounts.
    viewer = await ws.add_member(Role.VIEWER)
    seen = await report(client, viewer, "licences")
    assert not AMOUNTS & {c["key"] for c in seen["columns"]}
    assert "SYN-AA-0312" in _by_licence(seen)


async def test_ac2_pack_gating(
    client: httpx.AsyncClient, ws: Workspace, make_workspace: WorkspaceFactory
) -> None:
    # The UK pack defines no duty-relief programmes: no licences report there.
    gb = await make_workspace(country="GB", currency="GBP", fiscal_year_start_month=4)
    keys = {
        i["key"]
        for i in (await ok(await client.get(f"{API}/reports", headers=gb.headers())))["items"]
    }
    assert "licences" not in keys
    assert "lc" in keys
    r = await client.get(f"{API}/reports/licences", headers=gb.headers())
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == copy.REPORTS["not_available"]
    missing = await client.post(
        EXPORTS, json={"report": "licences", "format": "xlsx"}, headers=gb.headers()
    )
    assert missing.status_code == 404, missing.text
    # India offers it with its programmes; an EU pack offers it with the EU's, not India's.
    in_keys = {
        i["key"]: i
        for i in (await ok(await client.get(f"{API}/reports", headers=ws.headers())))["items"]
    }
    assert "licences" in in_keys
    de = await make_workspace(country="DE", currency="EUR", fiscal_year_start_month=1)
    de_items = {
        i["key"]: i
        for i in (await ok(await client.get(f"{API}/reports", headers=de.headers())))["items"]
    }
    de_type = next(c for c in de_items["licences"]["columns"] if c["key"] == "type")
    assert "INWARD_PROCESSING" in _codes(de_type)
    assert AA not in _codes(de_type)


async def test_ac3_filters_groups(client: httpx.AsyncClient, ws: Workspace) -> None:
    await _ledger(client, ws)
    h = ws.headers()
    got = await report(client, h, "licences", filters={"type": [AA]})
    search = await report(client, h, "licences", filters={"q": "aa-0312"})
    assert _numbers(search) == ["SYN-AA-0312"]
    assert _numbers(got) == ["SYN-AA-USD", "SYN-AA-0312"]
    assert total(got["totals"], "eo_balance_base") == [("INR", "3960000.00")]
    got = await report(client, h, "licences", filters={"type": [AA, EPCG]})
    assert len(got["rows"]) == 4
    got = await report(client, h, "licences", filters={"status": ["closure_applied"]})
    assert _numbers(got) == ["SYN-EPCG-2"]
    got = await report(client, h, "licences", filters={"status": ["active", "closure_applied"]})
    assert len(got["rows"]) == 4
    window = {"from": "2027-01-01", "to": "2027-12-31"}
    got = await report(client, h, "licences", filters={"eo_deadline": window})
    assert _numbers(got) == ["SYN-AA-USD", "SYN-AA-0312"]
    got = await report(
        client, h, "licences", filters={"type": [EPCG], "eo_deadline": {"from": "2031-06-01"}}
    )
    assert _numbers(got) == ["SYN-EPCG-1"]
    # An unknown programme is refused, like any enum option.
    r = await client.get(
        f"{API}/reports/licences", params={"filters": '{"type": ["NOPE"]}'}, headers=h
    )
    assert r.status_code == 422, r.text

    by_type = await report(client, h, "licences", group_by="type")
    groups = {g["key"]: g for g in by_type["groups"]}
    assert set(groups) == {AA, EPCG}
    assert groups[AA]["count"] == 2
    assert total(groups[AA], "eo_balance_base") == [("INR", "3960000.00")]
    assert total(groups[AA], "eo_required_base") == [("INR", "5200000.00")]
    assert total(groups[AA], "eo_fulfilled_base") == [("INR", "1240000.00")]
    assert total(groups[EPCG], "eo_balance_base") == [("INR", "800000.00")]
    assert total(by_type["totals"], "eo_balance_base") == [("INR", "4760000.00")]
    by_status = await report(client, h, "licences", group_by="status")
    blocks = {g["key"]: g for g in by_status["groups"]}
    assert set(blocks) == {"active", "closure_applied"}
    assert blocks["active"]["count"] == 3
    assert total(blocks["closure_applied"], "eo_required_base") == [("INR", "200000.00")]
    # Group totals add up to the report total.
    assert sum(g["count"] for g in by_status["groups"]) == by_status["totals"]["count"] == 4


async def test_ac4_export_isolation_queries(
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    storage: Any,
    queue: Any,
    api_engine: AsyncEngine,
) -> None:
    await _ledger(client, ws)
    h = ws.headers()
    # XLSX export: the visible columns, the rows in report order.
    job = await ok(
        await client.post(EXPORTS, json={"report": "licences", "format": "xlsx"}, headers=h), 202
    )
    assert await run_export(ws, storage, job["id"]) == "ready"
    sheet = load_workbook(io.BytesIO(await export_file(ws, storage, job["id"], ".xlsx")))
    rows = [list(r) for r in sheet.worksheets[0].iter_rows(values_only=True)]
    shown = [c["label"] for c in (await report(client, h, "licences"))["columns"]]
    assert rows[0] == shown
    assert [r[0] for r in rows[1:] if r[0] and str(r[0]).startswith("SYN-")] == [
        "SYN-AA-USD",
        "SYN-AA-0312",
        "SYN-EPCG-2",
        "SYN-EPCG-1",
    ]

    # Tenant isolation: the other workspace (EU pack, also has licence programmes) sees only its own.
    assert (await report(client, other_ws.headers(), "licences"))["rows"] == []
    await ok(
        await client.post(
            LICENCES,
            json={
                "number": "OTHER-TENANT-IP",
                "programme_code": "INWARD_PROCESSING",
                "issued_on": "2026-10-01",
                "import_valid_until": "2027-09-30",
                "eo_due_on": "2028-03-31",
                "currency": "EUR",
                "duty_saved": "1000.00",
                "eo_required_value": "50000.00",
                "items": [{"description": "Steel coil", "unit": "KGM", "allowed_value": "9000.00"}],
            },
            headers=other_ws.headers(),
        ),
        201,
    )
    assert "OTHER-TENANT-IP" not in _by_licence(await report(client, h, "licences"))
    assert set(_by_licence(await report(client, other_ws.headers(), "licences"))) == {
        "OTHER-TENANT-IP"
    }
    assert len(await every_row(client, h, "licences", limit=2)) == 4

    # Constant statement count per page, however many licences and links there are.
    with counting(api_engine) as few:
        small = await report(client, h, "licences", group_by="type")
    for n in range(4):
        lic = await _licence(client, ws, number=f"SYN-AA-Q{n}")
        await _export(client, ws, lic, "1000.00", f"SB-200000{n}")
    with counting(api_engine) as many:
        large = await report(client, h, "licences", group_by="type")
    assert large["totals"]["count"] > small["totals"]["count"]
    assert len(many) == len(few)


async def test_missing_rate_blanks_base_amounts_and_totals(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    """A USD licence with no USD rate: its base amounts are blank, and the totals they would
    join are blank too (`strict_total`), never a partial sum. Percent fulfilled needs no rate."""
    inr = await _licence(client, ws, number="SYN-AA-INR", required="100000.00")
    await _export(client, ws, inr, "25000.00", "SB-3000001")
    usd = await _licence(client, ws, number="SYN-AA-NORATE", currency="USD", required="50000.00")
    await _export(client, ws, usd, "10000.00", "SB-3000002")
    data = await report(client, ws.headers(), "licences")
    rows = _by_licence(data)
    row = rows["SYN-AA-NORATE"]
    assert (row["eo_required_base"], row["eo_fulfilled_base"], row["eo_balance_base"]) == (
        None,
        None,
        None,
    )
    assert row["fulfilled"] == "20.00"
    assert rows["SYN-AA-INR"]["eo_balance_base"] == "75000.00"
    for column in ("eo_required_base", "eo_fulfilled_base", "eo_balance_base"):
        assert total(data["totals"], column) == [("INR", None)], column
    by_type = await report(client, ws.headers(), "licences", group_by="type")
    (block,) = by_type["groups"]
    assert total(block, "eo_balance_base") == [("INR", None)]
    # With the rate recorded the same report totals again.
    await fx(client, ws, "USD", "INR", "84.00", "2026-11-30")
    data = await report(client, ws.headers(), "licences")
    assert total(data["totals"], "eo_balance_base") == [("INR", "3435000.00")]
