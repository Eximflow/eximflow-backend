"""The packing-list builder (SHP-11, ADR 0092): packages, totals, checks, finalize into the PL
document through compose, revision."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.execution.conftest import URL, booked, call, container, stuff
from tests.integration.shipments.helpers import system_ctx

NUM_A, NUM_B = "CSQU3054383", "MSKU1234565"


def rows(line_id: str, a: str | None = None, b: str | None = None) -> list[dict[str, Any]]:
    """800 bags of 25 kg in two ranges, 25.5 kg gross each (the cargo line's 20 000 / 20 400)."""
    common = {
        "shipment_line_id": line_id,
        "package_type": "BG",
        "quantity_per_package": "25",
        "quantity_unit": "KGM",
        "net_weight_per_package": "25",
        "gross_weight_per_package": "25.5",
        "weight_unit": "KGM",
        "length": "60",
        "width": "40",
        "height": "12",
        "dimension_unit": "CMT",
    }
    return [
        {**common, "container_id": a, "package_from": 1, "package_to": 400, "batch": "B7",
         "marks": "SYN/HAM/1-400"},
        {**common, "container_id": b, "package_from": 401, "package_to": 800, "batch": "B8"},
    ]  # fmt: skip


async def pl_documents(ws: Workspace, sid: str) -> list[tuple[int, str]]:
    async with tenant_session(system_ctx(ws), ws.sessions) as s:
        found = await s.execute(
            text(
                "SELECT version, doc_number FROM documents WHERE shipment_id = :sid"
                " AND document_type_code = 'PL' ORDER BY version"
            ),
            {"sid": sid},
        )
        return [(r[0], r[1]) for r in found]


async def test_empty_draft_then_saved_with_totals(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await booked(client, ws)
    sid, line = w["id"], w["line"]
    empty = await call(client, ws, "GET", f"{URL}/{sid}/packing-list")
    assert empty["exists"] is False
    assert empty["status"] == "draft"
    assert empty["can_finalize"] is False
    assert [c["code"] for c in empty["checks"]] == ["no_packages"]
    r = await client.put(
        f"{URL}/{sid}/packing-list",
        json={"packages": rows(line["id"]), "shipping_marks": "SYN/HAM", "notes": "Fumigated"},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    pl = r.json()
    assert r.headers["etag"]
    assert pl["exists"] is True
    assert [p["package_count"] for p in pl["packages"]] == [400, 400]
    first = pl["packages"][0]
    assert first["line_no"] == 1
    assert first["net_weight_kg"] == "10000.0000"
    assert first["gross_weight_kg"] == "10200.0000"
    assert first["volume_m3"] == "11.5200"  # 0.6 x 0.4 x 0.12 m x 400
    assert pl["computed"] == {
        "packages": 800,
        "net_weight_kg": "20000.0000",
        "gross_weight_kg": "20400.0000",
        "volume_m3": "23.0400",
    }
    assert pl["declared"] == pl["computed"]
    assert pl["checks"] == []
    assert pl["can_finalize"] is True
    # GET shows the same.
    again = await call(client, ws, "GET", f"{URL}/{sid}/packing-list")
    assert again["computed"] == pl["computed"]


async def test_checks_block_finalize_until_consistent(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await booked(client, ws)
    sid, line = w["id"], w["line"]
    a = await container(client, ws, sid, NUM_A)
    b = await container(client, ws, sid, NUM_B)
    await stuff(client, ws, sid, a["id"], line["id"], 400, "10200")
    await stuff(client, ws, sid, b["id"], line["id"], 400, "10200")
    # Packages not allocated to the packed containers.
    bad = await call(client, ws, "PUT", f"{URL}/{sid}/packing-list", {"packages": rows(line["id"])})
    assert "package_unallocated" in {c["code"] for c in bad["checks"]}
    r = await client.post(f"{URL}/{sid}/packing-list/finalize", headers=ws.headers())
    assert r.status_code == 409
    details = r.json()["details"]
    assert details["code"] == "packing_list_inconsistent"
    assert {c["code"] for c in details["checks"]} >= {
        "package_unallocated",
        "container_contents_mismatch",
    }
    # Swapped containers: contents still disagree per container? No: 400 and 400 both ways.
    good = await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {"packages": rows(line["id"], a["id"], b["id"])},
    )
    assert good["checks"] == []
    assert good["packages"][0]["container_number"] == NUM_A
    # Overlapping numbers never save.
    overlap = rows(line["id"], a["id"], b["id"])
    overlap[1]["package_from"] = 400
    r = await client.put(
        f"{URL}/{sid}/packing-list", json={"packages": overlap}, headers=ws.headers()
    )
    assert r.status_code == 422
    # A row naming a line or container of another shipment.
    other = await booked(client, ws)
    foreign = rows(other["line"]["id"])
    r = await client.put(
        f"{URL}/{sid}/packing-list", json={"packages": foreign}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "line_not_found"


async def test_finalize_drafts_the_pl_document_and_locks_the_list(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    w = await booked(client, ws)
    sid, line = w["id"], w["line"]
    await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {"packages": rows(line["id"]), "shipping_marks": "SYN/HAM"},
    )
    r = await client.post(f"{URL}/{sid}/packing-list/finalize", headers=ws.headers())
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["packing_list"]["status"] == "final"
    assert out["packing_list"]["revision"] == 1
    assert out["packing_list"]["document_id"] == out["document_id"]
    assert out["approval_id"]
    generated = await call(
        client, ws, "GET", f"/api/v1/generated-documents/{out['generated_document_id']}"
    )
    assert generated["document_type_code"] == "PL"
    assert generated["status"] in ("proposed", "blocked")
    html = await client.get(
        f"/api/v1/generated-documents/{out['generated_document_id']}/html", headers=ws.headers()
    )
    assert html.status_code == 200, html.text
    assert "SYN/HAM/1-400" in html.text
    assert "B8" in html.text
    assert "23.04" in html.text  # total volume (m³)
    docs = await pl_documents(ws, sid)
    assert len(docs) == 1
    number = docs[0][1]
    # Final: saving needs a reason, and puts it back to draft.
    r = await client.put(
        f"{URL}/{sid}/packing-list", json={"packages": rows(line["id"])}, headers=ws.headers()
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "packing_list_final"
    r = await client.post(f"{URL}/{sid}/packing-list/finalize", headers=ws.headers())
    assert r.status_code == 409
    revised_rows = rows(line["id"])
    revised_rows[0]["batch"] = "B7-REV"
    revised = await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {"packages": revised_rows, "revision_reason": "Batch number corrected"},
    )
    assert revised["status"] == "draft"
    assert revised["revision_reason"] == "Batch number corrected"
    again = await call(client, ws, "POST", f"{URL}/{sid}/packing-list/finalize")
    assert again["packing_list"]["revision"] == 2
    docs = await pl_documents(ws, sid)
    assert [d[0] for d in docs] == [1, 2]
    assert {d[1] for d in docs} == {number}  # a new version keeps its number
    # The packed line can't be removed now.
    r = await client.delete(f"{URL}/{sid}/lines/{line['id']}", headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "line_has_packages"


async def test_declared_totals_print_and_need_a_reason(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await booked(client, ws)
    sid, line = w["id"], w["line"]
    r = await client.put(
        f"{URL}/{sid}/packing-list",
        json={"packages": rows(line["id"]), "total_gross_weight_kg": "20450"},
        headers=ws.headers(),
    )
    assert r.status_code == 422
    pl = await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {
            "packages": rows(line["id"]),
            "total_gross_weight_kg": "20450",
            "override_reason": "Weighbridge figure",
        },
    )
    assert pl["declared"]["gross_weight_kg"] == "20450.0000"
    overridden = next(c for c in pl["checks"] if c["code"] == "total_overridden")
    assert overridden["blocking"] is False
    assert pl["can_finalize"] is True


async def test_gross_override_below_computed_net_blocks_finalize_after_reload(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await booked(client, ws)
    path = f"{URL}/{w['id']}/packing-list"
    packages = rows(w["line"]["id"])
    await call(
        client,
        ws,
        "PUT",
        path,
        {
            "packages": packages,
            "total_gross_weight_kg": "19800",
            "override_reason": "Scale ticket",
        },
    )
    draft = await call(client, ws, "GET", path)
    assert draft["can_finalize"] is False
    assert [c["code"] for c in draft["checks"] if c["blocking"]] == ["gross_total_below_net"]
    response = await client.post(f"{path}/finalize", headers=ws.headers())
    assert response.status_code == 409
    assert response.json()["details"]["checks"][0]["code"] == "gross_total_below_net"
    corrected = await call(client, ws, "PUT", path, {"packages": packages})
    assert corrected["can_finalize"] is True


async def test_packing_list_guards(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await booked(client, ws)
    sid = w["id"]
    r = await client.post(f"{URL}/{sid}/packing-list/finalize", headers=ws.headers())
    assert r.status_code == 404
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(f"{URL}/{sid}/packing-list", headers=viewer)).status_code == 200
    r = await client.put(f"{URL}/{sid}/packing-list", json={"packages": []}, headers=viewer)
    assert r.status_code == 403
    r = await client.put(
        f"{URL}/{sid}/packing-list",
        json={"packages": []},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    assert r.status_code == 412
    await call(client, ws, "PUT", f"{URL}/{sid}/packing-list", {"packages": []})
    r = await client.post(f"{URL}/{sid}/packing-list/finalize", headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "packing_list_empty"
    missing = f"{URL}/01936f1e-0000-7000-8000-000000000000/packing-list"
    assert (await client.get(missing, headers=ws.headers())).status_code == 404


async def test_a_container_named_by_packages_stays(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await booked(client, ws)
    sid, line = w["id"], w["line"]
    a = await container(client, ws, sid, NUM_A)
    await call(
        client, ws, "PUT", f"{URL}/{sid}/packing-list", {"packages": rows(line["id"], a["id"])}
    )
    r = await client.delete(f"{URL}/{sid}/containers/{a['id']}", headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["dependents"][0]["subject_type"] == "packing_list_package"


async def test_product_packings_suggest_and_fill_rows(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    """Products-pricing's packings (ADR 0082): the builder suggests how each line packs and
    fills a row's per-package figures from the packing it names; given figures win."""
    from tests.integration.execution.conftest import add_line, make_shipment

    tag = uuid.uuid4().hex[:6]
    product = await call(
        client,
        ws,
        "POST",
        "/api/v1/products",
        {"sku": f"RES-{tag}", "name": "Synthetic resin", "category": "chemicals", "unit": "KGM"},
        code=201,
    )
    bag = await call(
        client,
        ws,
        "POST",
        f"/api/v1/products/{product['id']}/packings",
        {
            "name": "25 kg bag",
            "package_type": "BG",
            "quantity_per_package": "25",
            "net_weight": "25",
            "tare_weight": "0.5",
            "weight_unit": "KGM",
            "length": "60",
            "width": "40",
            "height": "12",
            "dimension_unit": "CMT",
            "is_default": True,
        },
        code=201,
    )
    s = await make_shipment(client, ws)
    sid = s["id"]
    line = await add_line(client, ws, sid, product_id=product["id"])
    other = await add_line(client, ws, sid, packages_count=None, net_weight=None,
                           gross_weight=None, weight_unit=None)  # fmt: skip
    empty = await call(client, ws, "GET", f"{URL}/{sid}/packing-list")
    [suggestion] = empty["suggestions"]
    assert suggestion["shipment_line_id"] == line["id"]
    assert suggestion["product_packing_id"] == bag["id"]
    assert suggestion["packages"] == 800
    assert suggestion["net_weight"] == "20000.0000"
    assert suggestion["gross_weight"] == "20400.0000"
    pl = await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {
            "packages": [
                {"shipment_line_id": line["id"], "package_from": 1, "package_to": 800,
                 "product_packing_id": bag["id"], "marks": "SYN/1-800"},
                {"shipment_line_id": other["id"], "package_from": 801, "package_to": 1600,
                 "package_type": "CT"},
            ]
        },
    )  # fmt: skip
    row = pl["packages"][0]
    assert row["product_packing_id"] == bag["id"]
    assert (row["package_type"], row["quantity_per_package"]) == ("BG", "25.0000")
    assert row["gross_weight_per_package"] == "25.5000"
    assert row["dimension_unit"] == "CMT"
    assert row["gross_weight_kg"] == "20400.0000"
    assert row["volume_m3"] == "23.0400"
    assert "line_weight_mismatch" not in {c["code"] for c in pl["checks"]}
    # Figures given on the row win over the packing's.
    own = await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {
            "packages": [
                {"shipment_line_id": line["id"], "package_from": 1, "package_to": 800,
                 "product_packing_id": bag["id"], "package_type": "SA",
                 "net_weight_per_package": "25", "gross_weight_per_package": "25.6",
                 "weight_unit": "KGM"},
            ]
        },
    )  # fmt: skip
    assert own["packages"][0]["package_type"] == "SA"
    assert own["packages"][0]["gross_weight_per_package"] == "25.6000"
    # A packing of another product, or a line without a product, is refused.
    for row_line, code in ((other["id"], "packing_without_product"),):
        r = await client.put(
            f"{URL}/{sid}/packing-list",
            json={"packages": [{"shipment_line_id": row_line, "package_from": 1,
                                "package_to": 2, "product_packing_id": bag["id"]}]},
            headers=ws.headers(),
        )  # fmt: skip
        assert r.status_code == 422
        assert r.json()["details"]["code"] == code
    r = await client.put(
        f"{URL}/{sid}/packing-list",
        json={"packages": [{"shipment_line_id": line["id"], "package_from": 1, "package_to": 2,
                            "product_packing_id": str(uuid.uuid4())}]},
        headers=ws.headers(),
    )  # fmt: skip
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "packing_not_found"


@pytest.mark.parametrize("stuffing", ["none", "count", "gross"])
async def test_container_summary_from_package_ranges(
    client: httpx.AsyncClient, ws: Workspace, stuffing: str
) -> None:
    """Package ranges supply missing masses even with count-only stuffing."""
    w = await booked(client, ws)
    sid = w["id"]
    a = await container(client, ws, sid, NUM_A, seal_numbers=["QA-SEAL-04"])
    if stuffing != "none":
        gross = "20400" if stuffing == "gross" else None
        await stuff(client, ws, sid, a["id"], w["line"]["id"], 800, gross)
    await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {"packages": rows(w["line"]["id"], a["id"], a["id"])},
    )
    out = await call(client, ws, "POST", f"{URL}/{sid}/packing-list/finalize")
    html = await client.get(
        f"/api/v1/generated-documents/{out['generated_document_id']}/html", headers=ws.headers()
    )
    assert html.status_code == 200
    summary = html.text.split("QA-SEAL-04")[-1].split("</tr>")[0]
    assert "QA-SEAL-04" in html.text
    for cell in ("800", "20000", "20400", "KGM"):
        assert f">{cell}<" in summary
