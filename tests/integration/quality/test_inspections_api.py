"""Quality checks (QC-01, QC-02; ADR 0135): against a spec version, linked to a purchase-order line,
a shipment line and a lot reference; results judged per parameter; complete, cancel, concession;
list filters; permissions; concurrency; idempotency."""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.core.constants import Role
from tests.integration.buying.support import opening_lot
from tests.integration.conftest import Workspace
from tests.integration.quality.support import (
    INSPECTIONS,
    PRODUCTS,
    code,
    inspection,
    match,
    ok,
    param_id,
    party,
    passing,
    patch_inspection,
    product,
    purchase_order,
    spec,
)

pytestmark = pytest.mark.asyncio


def result(s: dict[str, object], name: str, value: str | None, **kw: object) -> dict[str, object]:
    return {"spec_parameter_id": param_id(s, name), "result": value, **kw}


async def test_record_against_a_po_line_with_results_judged_per_parameter(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    supplier = await party(client, ws, ["supplier"])
    lab = await party(client, ws, ["inspection_agency"], legal_name="Synthetic Labs")
    po = await purchase_order(client, ws, str(supplier["id"]), p["id"])
    line_id = po["lines"][0]["id"]
    lot = (await opening_lot(client, ws, p["id"], "16000"))["id"]  # inspections reference real lots
    r = await client.post(
        INSPECTIONS,
        json={
            "product_id": p["id"],
            "inspection_type": "incoming",
            "results_source": "third_party",
            "inspected_on": "2026-11-25",
            "agency_party_id": lab["id"],
            "batch_number": "B-2611-01",
            "manufactured_on": "2026-11-20",
            "expires_on": "2028-11-19",
            "quantity": "16000",
            "quantity_unit": "kgm",
            "purchase_order_line_id": line_id,
            "lot_id": lot,
            "results": [
                result(s, "Assay (GC)", "99.82"),
                result(s, "Water", "600", unit="ppm"),
            ],
        },
        headers=ws.headers(),
    )
    insp = ok(r, 201)
    assert r.headers["etag"] == 'W/"1"'
    assert insp["ref"].startswith("QC/")
    assert (insp["spec_id"], insp["spec_grade"], insp["spec_revision"]) == (s["id"], "Technical", 1)
    # The purchase order comes from its line.
    assert (insp["purchase_order_id"], insp["purchase_order_line_id"]) == (po["id"], line_id)
    assert (insp["lot_id"], insp["agency_name"], insp["quantity"]) == (
        lot,
        "Synthetic Labs",
        "16000.0000",
    )
    rows = {x["parameter"]: x for x in insp["results"]}
    assert (rows["Assay (GC)"]["outcome"], rows["Assay (GC)"]["specification"]) == (
        "pass",
        ">= 99.5 %",
    )
    # 600 ppm = 0.06 %, within 0.5 %.
    assert (rows["Water"]["outcome"], rows["Water"]["value"]) == ("pass", "0.06")
    assert rows["Appearance"]["result"] is None
    assert insp["outcome"] == "incomplete"
    assert insp["counts"] == {
        "parameters": 4,
        "passed": 2,
        "failed": 0,
        "reported": 0,
        "not_evaluated": 0,
        "missing": 1,
        "needs_review": 0,
    }

    done = await patch_inspection(
        client,
        ws,
        insp,
        {
            "results": [result(s, "Appearance", "clear, colourless liquid.")],
            "status": "completed",
            "disposition": "accepted",
        },
    )
    assert (done["status"], done["outcome"], done["disposition"]) == (
        "completed",
        "pass",
        "accepted",
    )
    assert done["completed_at"] is not None
    by_lot = ok(await client.get(f"{INSPECTIONS}?lot_id={lot}", headers=ws.headers()))
    assert [x["id"] for x in by_lot["items"]] == [insp["id"]]
    by_po = ok(
        await client.get(
            f"{INSPECTIONS}?purchase_order_id={po['id']}&outcome=pass", headers=ws.headers()
        )
    )
    assert [x["id"] for x in by_po["items"]] == [insp["id"]]


async def test_failing_results_fail_and_accepting_them_needs_a_concession(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    insp = await inspection(
        client,
        ws,
        p["id"],
        results=[*passing(s)[:2], result(s, "Appearance", "Yellowish liquid")],
    )
    assert insp["outcome"] == "fail"
    rows = {x["parameter"]: x for x in insp["results"]}
    assert (rows["Appearance"]["outcome"], rows["Appearance"]["reason"]) == ("fail", "not_accepted")
    assert rows["Appearance"]["reason_label"] == "Not one of the accepted answers."
    r = await patch_inspection(
        client, ws, insp, {"status": "completed", "disposition": "accepted"}, status=422
    )
    assert r["details"]["code"] == "concession_reason_required"
    done = await patch_inspection(
        client,
        ws,
        insp,
        {
            "status": "completed",
            "disposition": "accepted",
            "disposition_reason": "Buyer accepts the colour for this lot (deviation 12)",
        },
    )
    assert (done["status"], done["outcome"], done["disposition"]) == (
        "completed",
        "fail",
        "accepted",
    )


async def test_completing_needs_results(client: httpx.AsyncClient, ws: Workspace) -> None:
    p = await product(client, ws)
    await spec(client, ws, p["id"])
    insp = await inspection(client, ws, p["id"])
    r = await patch_inspection(client, ws, insp, {"status": "completed"}, status=409)
    assert r["details"]["code"] == "inspection_no_results"


async def test_a_completed_check_is_locked_but_takes_a_disposition(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    insp = await inspection(client, ws, p["id"], results=passing(s))
    done = await patch_inspection(client, ws, insp, {"status": "completed"})
    for body in (
        {"results": [result(s, "Water", "0.9")]},
        {"batch_number": "B-X"},
        {"status": "completed"},
    ):
        r = await patch_inspection(client, ws, done, body, status=409)
        assert r["details"]["code"] == "inspection_closed", body
    held = await patch_inspection(
        client, ws, done, {"disposition": "on_hold", "notes": "Waiting for the buyer"}
    )
    assert (held["disposition"], held["notes"]) == ("on_hold", "Waiting for the buyer")
    r = await patch_inspection(client, ws, held, {"status": "cancelled"}, status=422)
    assert r["details"]["code"] == "cancel_reason_required"
    cancelled = await patch_inspection(
        client, ws, held, {"status": "cancelled", "cancel_reason": "Wrong batch tested"}
    )
    assert (cancelled["status"], cancelled["cancel_reason"]) == ("cancelled", "Wrong batch tested")
    r = await patch_inspection(client, ws, cancelled, {"notes": "x"}, status=409)
    assert r["details"]["code"] == "inspection_closed"


async def test_results_validation(client: httpx.AsyncClient, ws: Workspace) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    insp = await inspection(client, ws, p["id"])
    unknown = {"spec_parameter_id": str(uuid.uuid4()), "result": "1"}
    r = await patch_inspection(client, ws, insp, {"results": [unknown]}, status=422)
    assert r["details"]["code"] == "parameter_unknown"
    twice = [result(s, "Water", "0.1"), result(s, "Water", "0.2")]
    r = await patch_inspection(client, ws, insp, {"results": twice}, status=422)
    assert r["details"]["code"] == "parameter_twice"
    unreadable = await patch_inspection(client, ws, insp, {"results": [result(s, "Water", "0,05")]})
    water = next(x for x in unreadable["results"] if x["parameter"] == "Water")
    assert (water["outcome"], water["reason"]) == ("not_evaluated", "unreadable")
    assert unreadable["outcome"] == "incomplete"
    # A remark without a measurement must not silently delete an existing result.
    await patch_inspection(
        client,
        ws,
        unreadable,
        {"results": [result(s, "Water", None, remarks="Sample B")]},
        status=422,
    )
    # The same version is still valid for an explicit removal.
    removed = await patch_inspection(
        client, ws, unreadable, {"results": [result(s, "Water", None)]}
    )
    assert next(x for x in removed["results"] if x["parameter"] == "Water")["result"] is None


async def test_the_spec_in_force_on_the_date_is_used_by_default(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    v1 = await spec(client, ws, p["id"], effective_from="2026-01-01")
    v2 = await spec(client, ws, p["id"], effective_from="2026-07-01")
    early = await inspection(client, ws, p["id"], inspected_on="2026-03-01")
    late = await inspection(client, ws, p["id"], inspected_on="2026-08-01")
    assert (early["spec_id"], late["spec_id"]) == (v1["id"], v2["id"])
    r = await client.post(
        INSPECTIONS,
        json={"product_id": p["id"], "inspection_type": "production", "inspected_on": "2025-01-01"},
        headers=ws.headers(),
    )
    assert (r.status_code, code(r)) == (422, "spec_none_on_date")
    draft = await spec(client, ws, p["id"], activate=False, effective_from="2027-01-01")
    r = await client.post(
        INSPECTIONS,
        json={"product_id": p["id"], "inspection_type": "production", "spec_id": draft["id"]},
        headers=ws.headers(),
    )
    assert (r.status_code, code(r)) == (422, "spec_not_in_force")
    other = await product(client, ws)
    r = await client.post(
        INSPECTIONS,
        json={"product_id": other["id"], "inspection_type": "production", "spec_id": v1["id"]},
        headers=ws.headers(),
    )
    assert (r.status_code, code(r)) == (422, "spec_other_product")


async def test_the_spec_changes_only_while_no_results_are_entered(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    v1 = await spec(client, ws, p["id"], effective_from="2026-01-01")
    v2 = await spec(client, ws, p["id"], effective_from="2026-07-01")
    insp = await inspection(client, ws, p["id"], spec_id=v2["id"])
    moved = await patch_inspection(client, ws, insp, {"spec_id": v1["id"]})
    assert moved["spec_id"] == v1["id"]
    with_results = await patch_inspection(client, ws, moved, {"results": passing(v1)})
    r = await patch_inspection(client, ws, with_results, {"spec_id": v2["id"]}, status=409)
    assert r["details"]["code"] == "inspection_spec_change"


async def test_links_must_agree_with_the_product(client: httpx.AsyncClient, ws: Workspace) -> None:
    p = await product(client, ws)
    await spec(client, ws, p["id"])
    other = await product(client, ws)
    supplier = await party(client, ws, ["supplier"])
    po = await purchase_order(client, ws, str(supplier["id"]), other["id"])
    line_id = po["lines"][0]["id"]
    cases = [
        ({"purchase_order_line_id": line_id}, "po_line_product"),
        ({"purchase_order_line_id": str(uuid.uuid4())}, "po_line_not_found"),
        ({"purchase_order_id": str(uuid.uuid4())}, "po_not_found"),
        ({"shipment_id": str(uuid.uuid4())}, "shipment_not_found"),
        ({"shipment_line_id": str(uuid.uuid4())}, "shipment_line_not_found"),
        ({"agency_party_id": str(uuid.uuid4())}, "agency_not_found"),
        ({"supplier_coa_document_id": str(uuid.uuid4())}, "document_not_found"),
    ]
    for extra, error in cases:
        r = await client.post(
            INSPECTIONS,
            json={"product_id": p["id"], "inspection_type": "incoming", **extra},
            headers=ws.headers(),
        )
        assert (r.status_code, code(r)) == (422, error), extra
    r = await client.post(
        INSPECTIONS,
        json={"product_id": p["id"], "inspection_type": "incoming", "quantity": "5"},
        headers=ws.headers(),
    )
    assert r.status_code == 422
    r = await client.post(
        INSPECTIONS,
        json={"product_id": str(uuid.uuid4()), "inspection_type": "incoming"},
        headers=ws.headers(),
    )
    assert r.status_code == 404


async def test_permissions_concurrency_and_tenants(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    insp = await inspection(client, ws, p["id"])
    url = f"{INSPECTIONS}/{insp['id']}"
    viewer = await ws.add_member(Role.VIEWER)
    finance = await ws.add_member(Role.FINANCE)
    for headers in (viewer, finance):
        assert (await client.get(url, headers=headers)).status_code == 200
        r = await client.patch(url, json={"notes": "x"}, headers={**headers, **match(1)})
        assert r.status_code == 403
        r = await client.post(
            INSPECTIONS,
            json={"product_id": p["id"], "inspection_type": "incoming"},
            headers=headers,
        )
        assert r.status_code == 403
    assert (await client.patch(url, json={"notes": "x"}, headers=ws.headers())).status_code == 428
    stale = await client.patch(url, json={"notes": "x"}, headers={**ws.headers(), **match(7)})
    assert stale.status_code == 412
    assert (await client.get(url, headers=other_ws.headers())).status_code == 404
    listed = ok(await client.get(INSPECTIONS, headers=other_ws.headers()))
    assert insp["id"] not in {x["id"] for x in listed["items"]}
    assert (
        await client.get(f"{INSPECTIONS}/{uuid.uuid4()}", headers=ws.headers())
    ).status_code == 404
    history = ok(
        await client.get(
            f"/api/v1/audit?subject_type=inspection&subject_id={insp['id']}", headers=ws.headers()
        )
    )
    assert history["items"][0]["summary"].startswith(f"Quality check {insp['ref']}")
    assert s["id"]


async def test_create_is_idempotent_and_the_list_paginates(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    await spec(client, ws, p["id"])
    headers = {**ws.headers(), "Idempotency-Key": f"qc-{uuid.uuid4()}"}
    body = {
        "product_id": p["id"],
        "inspection_type": "pre_shipment",
        "inspected_on": "2026-11-01",
        "batch_number": f"B-{uuid.uuid4().hex[:8]}",
    }
    first = ok(await client.post(INSPECTIONS, json=body, headers=headers), 201)
    again = ok(await client.post(INSPECTIONS, json=body, headers=headers), 201)
    assert again["id"] == first["id"]
    for day in ("2026-11-02", "2026-11-03"):
        await inspection(client, ws, p["id"], inspected_on=day)
    page = ok(await client.get(f"{INSPECTIONS}?product_id={p['id']}&limit=2", headers=ws.headers()))
    assert [x["inspected_on"] for x in page["items"]] == ["2026-11-03", "2026-11-02"]
    rest = ok(
        await client.get(
            f"{INSPECTIONS}?product_id={p['id']}&limit=2&cursor={page['next_cursor']}",
            headers=ws.headers(),
        )
    )
    assert [x["id"] for x in rest["items"]] == [first["id"]]
    by_batch = ok(
        await client.get(f"{INSPECTIONS}?q={first['batch_number']}", headers=ws.headers())
    )
    assert [x["id"] for x in by_batch["items"]] == [first["id"]]


async def test_lookup_finds_an_inspection_by_number(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    await spec(client, ws, p["id"])
    insp = await inspection(client, ws, p["id"])
    r = ok(await client.get(f"/api/v1/lookup?ref={insp['ref']}", headers=ws.headers()))
    assert str(insp["id"]) in str(r)
    assert PRODUCTS


async def test_a_lots_quality_status_is_its_latest_completed_check(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    """The seam the stock module reads (ADR 0135 §1)."""
    from app.db.session import tenant_session
    from app.repositories.activity import AuditRepository, EventRepository
    from app.repositories.numbering import NumberingRepository
    from app.repositories.quality import QualityRepositories
    from app.services.inspection_service import InspectionService
    from app.services.numbering_service import NumberingService
    from tests.integration.quality.support import sys_ctx

    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    lot = (await opening_lot(client, ws, p["id"], "100"))["id"]
    older = await inspection(client, ws, p["id"], lot_id=lot, inspected_on="2026-10-01")
    await patch_inspection(client, ws, older, {"results": passing(s), "status": "completed"})
    await inspection(client, ws, p["id"], lot_id=lot, inspected_on="2026-11-01")  # still open
    ctx = sys_ctx(ws)
    async with tenant_session(ctx, ws.sessions) as session:
        service = InspectionService(
            ctx,
            QualityRepositories.on(session),
            NumberingService(
                ctx,
                NumberingRepository(session),
                AuditRepository(session),
                fiscal_year_start_month=4,
            ),
            AuditRepository(session),
            EventRepository(session),
        )
        latest = await service.latest_for_lot(uuid.UUID(lot))
        nothing = await service.latest_for_lot(uuid.uuid4())
    assert latest is not None
    assert (str(latest.id), latest.outcome) == (older["id"], "pass")
    assert nothing is None


async def test_lot_history_tracks_quality_without_product_or_sibling_noise(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await spec(client, ws, p["id"])
    first = (await opening_lot(client, ws, p["id"], "100"))["id"]
    sibling = (await opening_lot(client, ws, p["id"], "200"))["id"]

    async def history(lot: str) -> list[str]:
        data = ok(
            await client.get(
                "/api/v1/audit",
                params={"subject_type": "lot", "subject_id": lot},
                headers=ws.headers(),
            )
        )
        return [r["summary"] for r in data["items"] if r["summary"].startswith("Quality check")]

    check = await inspection(client, ws, p["id"], lot_id=first, notes="Private lab note")
    label = f"Quality check {check['ref']}"
    assert await history(first) == [f"{label}: in progress, incomplete"]
    assert await history(sibling) == []
    moved = await patch_inspection(client, ws, check, {"lot_id": sibling})
    assert (await history(first))[0] == f"{label} removed from this lot"
    await patch_inspection(client, ws, moved, {"results": passing(s), "status": "completed"})
    assert await history(sibling) == [
        f"{label}: completed, passed",
        f"{label}: in progress, incomplete",
    ]
    assert len(await history(first)) == 2


async def test_inspection_lot_must_belong_to_product_and_workspace(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    p = await product(client, ws)
    await spec(client, ws, p["id"])
    other = await product(client, ws)
    wrong = (await opening_lot(client, ws, other["id"], "100"))["id"]
    foreign = await product(client, other_ws)
    outside = (await opening_lot(client, other_ws, foreign["id"], "100"))["id"]
    draft = await inspection(client, ws, p["id"])
    for lot_id, expected in ((wrong, "lot_product"), (outside, "lot_not_found")):
        res = await client.post(
            INSPECTIONS,
            json={"product_id": p["id"], "inspection_type": "incoming", "lot_id": lot_id},
            headers=ws.headers(),
        )
        assert (res.status_code, code(res)) == (422, expected)
        error = await patch_inspection(client, ws, draft, {"lot_id": lot_id}, status=422)
        assert error["details"]["code"] == expected
