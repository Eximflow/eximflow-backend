"""GSTR-1 offline-tool Excel workbook uploads end to end (#882): the `exp` worksheet becomes the same
Table 6A lines as the JSON (versions, idempotency, check), errors that store nothing, permissions,
entity scope and tenant isolation. Workbooks are built in memory; all data is synthetic (GSTINs
from `tests/packs/gstr1_samples.py`)."""

from __future__ import annotations

import base64
import io
import os
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from openpyxl import Workbook

from app.core import clock
from app.core.constants import Role
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.masters.support import member_headers
from tests.integration.payments.money_support import rows
from tests.integration.payments.support import API, NOW, ok
from tests.integration.tax_returns.test_tax_returns_api import (
    CHECKS,
    KIND,
    PERIOD,
    UPLOADS,
    count,
    footprint,
    igst_claim,
    line_for,
    problem,
    register,
    second_entity,
)
from tests.packs.gstr1_samples import GSTIN, OTHER_GSTIN, dump, example, gstr1

HEADERS = [
    "Export Type",
    "Invoice Number",
    "Invoice date",
    "Invoice Value",
    "Port Code",
    "Shipping Bill Number",
    "Shipping Bill Date",
    "Rate",
    "Taxable Value",
    "Cess Amount",
]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FILENAME = "GSTR1_offline_112026.xlsx"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):  # 2026-12-01: November 2026 is the last full month
        yield


def workbook(
    exp: list[list[object]] | None,
    *,
    sheet: str = "exp",
    header: bool = True,
    headers: list[str] = HEADERS,
    padding: int = 0,
) -> bytes:
    """The offline tool's layout: other sections' sheets, then `exp` with its summary block."""
    wb = Workbook()
    first = wb.active
    assert first is not None
    first.title = "Help Instruction"
    wb.create_sheet("b2b,sez,de").append(["GSTIN/UIN of Recipient", "Invoice Number"])
    if exp is not None:
        ws = wb.create_sheet(sheet)
        ws.append(["Summary For EXP(6)", None, None, None, None, None, None, None, None, "HELP"])
        ws.append([None, "No. of Invoices", None, "Total Invoice Value"])
        ws.append([None, len(exp), None, 0])
        if header:
            ws.append(headers)
        for row in exp:
            ws.append(row)
    wb.create_sheet("hsn(b2b)").append(["HSN", "Description"])
    master = wb.create_sheet("master")  # incompressible filler, as the template's own bulk
    for _ in range(padding):
        master.append([base64.b64encode(os.urandom(22_000)).decode()])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def example_rows() -> list[list[object]]:
    """The ticket's §7 rows; the 044 invoice in two rate rows."""
    return [
        [
            "WPAY",
            "EXP/26-27/041",
            "05-Nov-2026",
            1050000,
            "INMUN1",
            7801234,
            "07-Nov-2026",
            18,
            1000000,
            0,
        ],
        [
            "WPAY",
            "EXP/26-27/044",
            date(2026, 11, 18),
            420000,
            "innsa1",
            "7809999",
            "20-11-2026",
            18,
            300000,
            0,
        ],
        [
            "WPAY",
            "EXP/26-27/044",
            date(2026, 11, 18),
            420000,
            "innsa1",
            "7809999",
            "20-11-2026",
            12,
            100000,
            0,
        ],
    ]


def claim_row(made: dict[str, Any], *, inum: str | None = None) -> list[object]:
    """The workbook row of the claim's invoice; IGST derived from 18 % of the taxable value."""
    inv, sb = made["invoice"], made["sb"]
    taxable = Decimal(sb["data"]["igst_amount"]) * 100 / 18
    return [
        "WPAY",
        inum or inv["ref"],
        date.fromisoformat(inv["issue_date"]).strftime("%d-%b-%Y"),
        1050000,
        sb["customs_office"],
        sb["number"],
        date.fromisoformat(sb["declaration_date"]),
        18,
        float(taxable),
        None,
    ]


def send(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    data: bytes,
    *,
    filename: str = FILENAME,
    tax_id: str | None = GSTIN,
    period: str | None = PERIOD,
) -> Any:
    form = {"kind_code": KIND}
    if tax_id is not None:
        form["tax_id"] = tax_id
    if period is not None:
        form["period"] = period
    return client.post(UPLOADS, data=form, files={"file": (filename, data, XLSX)}, headers=headers)


async def audits(ws: Workspace) -> int:
    return await count(
        ws, "SELECT count(*) FROM audit_log WHERE subject_type = 'tax_return_upload'"
    )


def outcome(result: dict[str, Any]) -> list[tuple[str, str | None, list[str]]]:
    return [(r["status"], r["claim_id"], [d["field"] for d in r["diffs"]]) for r in result["rows"]]


# ---------------------------------------------------------------- AC3: upload end to end


async def test_workbook_upload_versions_and_check(client: httpx.AsyncClient, ws: Workspace) -> None:
    entity_id = await register(ws, GSTIN)
    a = await igst_claim(client, ws)
    b = await igst_claim(client, ws, issue_date="2026-11-10", sb_date="2026-11-12", igst="54000.00")
    data = workbook([claim_row(a), claim_row(b, inum="EXP/26-27/14")])
    made = ok(await send(client, ws.headers(), data, tax_id=f" {GSTIN.lower()} "), 201)
    assert made["entity_id"] == str(entity_id)
    assert (made["kind_code"], made["tax_id"], made["period"]) == (KIND, GSTIN, PERIOD)
    assert (made["version"], made["line_count"], made["filename"]) == (1, 2, FILENAME)
    assert await footprint(ws) == (1, 2, 1)
    [(summary,)] = await rows(
        ws, "SELECT summary FROM audit_log WHERE subject_id = :id", id=made["id"]
    )
    assert summary == "GSTR-1 (Table 6A exports) for 2026-11 uploaded (version 1, 2 export lines)"
    [(kind, payload)] = await rows(
        ws, "SELECT type, payload FROM domain_events WHERE subject_id = :id", id=made["id"]
    )
    assert (kind, payload["line_count"], payload["period"]) == ("tax_return.uploaded", 2, PERIOD)
    listed = ok(await client.get(f"{UPLOADS}/{made['id']}/lines", headers=ws.headers()))
    assert [(ln["line_no"], ln["invoice_number"]) for ln in listed["items"]] == [
        (1, a["invoice"]["ref"]),
        (2, "EXP/26-27/14"),
    ]
    first = listed["items"][0]
    assert (first["declaration_number"], first["declaration_date"], first["tax_paid"]) == (
        a["sb"]["number"],
        a["sb"]["declaration_date"],
        True,
    )
    assert first["invoice_date"] == a["invoice"]["issue_date"]

    params = {"kind_code": KIND, "period": PERIOD}
    from_workbook = ok(await client.get(CHECKS, params=params, headers=ws.headers()))
    assert from_workbook["upload"]["id"] == made["id"]
    assert from_workbook["counts"]["matched"] == 1
    assert from_workbook["counts"]["mismatch"] == 1
    assert sorted(outcome(from_workbook)) == sorted(
        [
            ("matched", a["claim"]["id"], []),
            ("mismatch", b["claim"]["id"], ["invoice_number"]),
        ]
    )

    # The same workbook again: 200, nothing stored.
    again = ok(await send(client, ws.headers(), data, filename="renamed.xlsx"), 200)
    assert again == made
    assert await footprint(ws) == (1, 2, 1)
    assert await audits(ws) == 1

    # The JSON of the same return: version 2, superseding the workbook's, and the same check.
    body = gstr1(line_for(a), line_for(b, inum="EXP/26-27/14"))
    v2 = ok(
        await client.post(
            UPLOADS,
            data={"kind_code": KIND},
            files={"file": ("GSTR1_112026.json", dump(body), "application/json")},
            headers=ws.headers(),
        ),
        201,
    )
    assert (v2["version"], v2["line_count"]) == (2, 2)
    every = ok(
        await client.get(UPLOADS, params={"include_superseded": "true"}, headers=ws.headers())
    )
    assert [(u["id"], u["superseded_at"] is None) for u in every["items"]] == [
        (v2["id"], True),
        (made["id"], False),
    ]
    from_json = ok(await client.get(CHECKS, params=params, headers=ws.headers()))
    assert from_json["upload"]["id"] == v2["id"]
    assert outcome(from_json) == outcome(from_workbook)
    assert from_json["counts"] == from_workbook["counts"]


async def test_workbook_example_lines(client: httpx.AsyncClient, ws: Workspace) -> None:
    """The ticket's §7 workbook: two lines, rate rows summed, IGST derived."""
    await register(ws, GSTIN)
    made = ok(await send(client, ws.headers(), workbook(example_rows())), 201)
    listed = ok(await client.get(f"{UPLOADS}/{made['id']}/lines", headers=ws.headers()))
    got = [
        (
            ln["invoice_number"],
            ln["invoice_date"],
            ln["port_code"],
            ln["declaration_number"],
            ln["declaration_date"],
            float(ln["taxable_value"]),
            float(ln["tax_amount"]),
        )
        for ln in listed["items"]
    ]
    assert got == [
        ("EXP/26-27/041", "2026-11-05", "INMUN1", "7801234", "2026-11-07", 1000000.0, 180000.0),
        ("EXP/26-27/044", "2026-11-18", "INNSA1", "7809999", "2026-11-20", 400000.0, 66000.0),
    ]


async def test_workbook_size_limits_and_warnings(client: httpx.AsyncClient, ws: Workspace) -> None:
    """A workbook the size of the official template (~6.7 MiB) is read; a JSON keeps 5 MB; only
    this route accepts the larger body. An unknown column is a warning, not a refusal."""
    await register(ws, GSTIN)
    big = workbook(example_rows(), padding=330)
    assert 6.5 * 2**20 < len(big) < 25 * 2**20
    made = ok(await send(client, ws.headers(), big), 201)
    assert (made["line_count"], made["warnings"]) == (2, [])
    # Another route still refuses a body above its old limit.
    r = await client.post(
        f"{API}/gov-files/import",
        data={"kind_code": "X"},
        files={"file": ("big.xlsx", big, XLSX)},
        headers=ws.headers(),
    )
    assert r.status_code == 413, r.text
    # A JSON over 5 MB and a workbook over 25 MB: 422 with each limit.
    json_big = b" " * (5 * 2**20 + 1)
    r = await client.post(
        UPLOADS,
        data={"kind_code": KIND},
        files={"file": ("GSTR1.json", json_big, "application/json")},
        headers=ws.headers(),
    )
    problem(r, 422, "tax_return_too_large")
    assert "5 MB" in r.json()["detail"]
    r = await send(client, ws.headers(), b"PK\x03\x04" + b"\x00" * (25 * 2**20 - 3))
    problem(r, 422, "tax_return_too_large")
    assert "25 MB" in r.json()["detail"]
    assert await footprint(ws) == (1, 2, 1)
    # Unknown columns: read without them, named in `warnings`.
    extra = workbook(
        [[*example_rows()[0], "65%", "note"]],
        headers=[*HEADERS, "Applicable % of Tax Rate", "Remarks"],
    )
    warned = ok(await send(client, ws.headers(), extra, period="2026-10"), 201)
    assert warned["line_count"] == 1
    assert warned["warnings"] == [
        "the exp worksheet's column 'Applicable % of Tax Rate' isn't read",
        "the exp worksheet's column 'Remarks' isn't read",
    ]
    listed = ok(await client.get(UPLOADS, headers=ws.headers()))
    assert "warnings" not in listed["items"][0]


# ---------------------------------------------------------------- AC4: errors store nothing

CASES = [
    "tax_return_header_required",
    "no_export_sheet",
    "not_gstr1_workbook",
    "tax_return_header_mismatch",
    "tax_return_format",
    "tax_return_tax_id_unknown",
]


@pytest.mark.parametrize("case", CASES, ids=CASES)
async def test_workbook_upload_errors(client: httpx.AsyncClient, ws: Workspace, case: str) -> None:
    await register(ws, GSTIN)
    good = workbook(example_rows())
    if case == "tax_return_header_required":
        for missing in ({"tax_id": None}, {"period": None}, {"tax_id": None, "period": None}):
            r = await send(client, ws.headers(), good, **missing)  # type: ignore[arg-type]
            details = problem(r, 422, case)
        assert "GSTIN and the tax period" in r.json()["detail"]
    elif case == "no_export_sheet":
        r = await send(client, ws.headers(), workbook(None))
        details = problem(r, 422, "tax_return_unreadable")
        assert details["reason"] == case
        assert "no worksheet named exp" in r.json()["detail"]
    elif case == "not_gstr1_workbook":
        r = await send(client, ws.headers(), workbook(example_rows(), header=False))
        assert problem(r, 422, "tax_return_unreadable")["reason"] == case
    elif case == "tax_return_header_mismatch":
        json_file = dump(example())
        for form, want in (
            ({"tax_id": OTHER_GSTIN}, {"tax_id": OTHER_GSTIN, "period": None}),
            ({"period": "2026-10"}, {"tax_id": None, "period": "2026-10"}),
        ):
            r = await client.post(
                UPLOADS,
                data={"kind_code": KIND, **form},
                files={"file": ("GSTR1_112026.json", json_file, "application/json")},
                headers=ws.headers(),
            )
            details = problem(r, 422, case)
            assert {k: details[k] for k in ("file_tax_id", "file_period", "tax_id", "period")} == {
                "file_tax_id": GSTIN,
                "file_period": PERIOD,
                **want,
            }
    elif case == "tax_return_format":
        legacy = b"\xd0\xcf\x11\xe0" + b"\x00" * 64
        for data, name in (
            (legacy, "GSTR1_offline.xls"),
            (good, "GSTR1_offline.xlsm"),
            (good, "exports.zip"),
            (b"Export Type,Invoice Number\n", "exp.csv"),
        ):
            r = await send(client, ws.headers(), data, filename=name)
            problem(r, 422, case)
        assert "offline tool's Excel workbook (.xlsx)" in r.json()["detail"]
    else:
        problem(await send(client, ws.headers(), good, tax_id=OTHER_GSTIN), 422, case)
    assert await footprint(ws) == (0, 0, 0)
    assert await audits(ws) == 0
    # A JSON upload without the new fields still works as before.
    if case == "tax_return_header_mismatch":
        r = await client.post(
            UPLOADS,
            data={"kind_code": KIND},
            files={"file": ("GSTR1_112026.json", dump(example()), "application/json")},
            headers=ws.headers(),
        )
        assert r.status_code == 201, r.text
        # Agreeing form values are accepted too.
        r = await client.post(
            UPLOADS,
            data={"kind_code": KIND, "tax_id": GSTIN.lower(), "period": PERIOD},
            files={"file": ("GSTR1_112026.json", dump(example()), "application/json")},
            headers=ws.headers(),
        )
        assert r.status_code == 200, r.text


async def test_workbook_hostile_files(client: httpx.AsyncClient, ws: Workspace) -> None:
    """Zip magic that isn't a workbook, a corrupt workbook, a bad period: 422, never 500."""
    await register(ws, GSTIN)
    good = workbook(example_rows())
    for data in (b"PK\x03\x04" + b"\x00" * 64, good[: len(good) // 2]):
        r = await send(client, ws.headers(), data)
        assert problem(r, 422, "tax_return_unreadable")["reason"] == "unreadable"
    r = await send(client, ws.headers(), good, period="2026-13")
    assert r.status_code == 422, r.text
    assert await footprint(ws) == (0, 0, 0)


# ---------------------------------------------------------------- AC5: permission and isolation


async def test_workbook_permission_and_isolation(
    client: httpx.AsyncClient, ws: Workspace, make_workspace: WorkspaceFactory
) -> None:
    await register(ws, GSTIN)
    data = workbook(example_rows())
    admin = await ws.add_member(Role.ADMIN)  # finance:read, no finance:write
    assert (await send(client, admin, data)).status_code == 403
    other = await second_entity(client, ws)
    await register(ws, OTHER_GSTIN, entity_id=other)
    member, membership_id = await member_headers(client, ws, Role.FINANCE)
    ok(
        await client.put(
            f"{API}/workspace/members/{membership_id}/entities",
            json={"entity_ids": [str(other)]},
            headers=ws.headers(),
        )
    )
    r = await send(client, member, data)
    assert r.status_code == 403, r.text
    assert await footprint(ws) == (0, 0, 0)
    # Their own entity's workbook goes through.
    ok(await send(client, member, data, tax_id=OTHER_GSTIN), 201)
    mine = ok(await send(client, ws.headers(), data), 201)
    tenant_b = await make_workspace()
    assert ok(await client.get(UPLOADS, headers=tenant_b.headers()))["items"] == []
    r = await client.get(f"{UPLOADS}/{mine['id']}/lines", headers=tenant_b.headers())
    assert r.status_code == 404, r.text
    problem(await send(client, tenant_b.headers(), data), 422, "tax_return_tax_id_unknown")
