"""The demo workspaces (BUILD_PROMPT §15, ADR 0064): what the prototype shows is there, through the
same API the frontend uses; seeding twice changes nothing; the EU importer is isolated."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from app.seed.demo import DemoClient, DemoReport, DemoWorld, MeridianSeeder, seed_demo
from app.seed.demo_data import (
    DEMO_ORG,
    EU_ORG,
    PARTIES,
    SHIPMENTS,
    USERS,
)
from app.seed.modules.work_ai import CLEARED_PARTY, PENDING_PARTY
from app.seed.modules.workspaces import DEMO_WORKSPACES


@pytest.fixture
def api(demo: list[DemoReport], demo_world: DemoWorld) -> DemoClient:
    return demo_world.client(DEMO_ORG)


@pytest.fixture
def eu(demo: list[DemoReport], demo_world: DemoWorld) -> DemoClient:
    return demo_world.client(EU_ORG, "demo_eu_")


async def shipments(api: DemoClient) -> dict[str, dict[str, Any]]:
    return {s["ref"]: s for s in (await api.get("shipments", limit=200))["items"]}


async def test_workspace_people_and_settings(api: DemoClient) -> None:
    ws = await api.get("workspace")
    assert ws["name"] == "Meridian Exports"
    assert (ws["country"], ws["base_currency"], ws["fiscal_year_start_month"]) == ("IN", "INR", 4)
    assert ws["timezone"] == "Asia/Kolkata"
    members = await api.get("workspace/members")
    assert Counter(m["role"] for m in members) == Counter(u.role.value for u in USERS)
    for user in USERS:  # every demo user can sign in with their role
        me = await api.get("me", user=user.key)
        assert me["role"] == user.role.value


async def test_parties_contacts_and_products(api: DemoClient) -> None:
    parties = {p["legal_name"]: p for p in (await api.get("parties", limit=200))["items"]}
    core = {p.legal_name for p in PARTIES}
    # The core parties plus the two the work_ai module adds for its screenings (#272).
    assert set(parties) == core | {PENDING_PARTY, CLEARED_PARTY}
    assert parties["Shah & Co. Customs Brokers"]["roles"] == ["customs_broker"]
    assert parties["Coastal Bank Ltd."]["roles"] == ["bank"]
    carriers = {p["display_name"] for p in parties.values() if "shipping_line" in p["roles"]}
    assert carriers == {"Hapag-Lloyd", "Maersk", "MSC", "CMA CGM", "ONE"}
    for name in core:
        assert await api.get(f"parties/{parties[name]['id']}/contacts"), name
    products = {p["sku"]: p for p in (await api.get("products", limit=200))["items"]}
    dg = {sku for sku, p in products.items() if p["is_dg"]}
    assert dg == {"CHM-ACE-995", "CHM-ETAC-IBC"}
    assert products["CHM-ACE-995"]["attributes"]["un_number"] == "UN1090"


async def test_shipments_exp_0384_to_0425_across_phases_and_lanes(api: DemoClient) -> None:
    ships = await shipments(api)
    assert set(ships) == {s.ref for s in SHIPMENTS}
    phases = Counter(s["phase"] for s in ships.values())
    for phase in ("planning", "pre_shipment", "in_transit", "post_shipment", "on_hold", "closed"):
        assert phases[phase] >= 1, phase
    # Every track has shipments in several of its states (the four status chips vary).
    for track in ("ops", "documents", "money", "regulatory"):
        assert len({s["tracks"][track]["state"] for s in ships.values()}) >= 3, track
    closed = ships["EXP-0384"]
    assert (closed["status"], closed["phase"]) == ("closed", "closed")
    assert all(t["complete"] for t in closed["tracks"].values())
    assert closed["tracks"]["money"]["state"] == "realised"  # India: e-BRC issued
    assert ships["EXP-0411"]["status"] == "on_hold"
    assert ships["EXP-0387"]["tracks"]["money"]["state"] == "partly_paid"
    # The deprecated single stage still spans the old board for one release.
    stages = Counter(s["stage"] for s in ships.values())
    for stage in ("planning", "booking", "docs", "customs", "at_sea", "arrived", "payment"):
        assert stages[stage] >= 1, stage
    lanes = {(s["pol"], s["pod"]) for s in ships.values()}
    for pod in ("DEHAM", "BEANR", "KRPUS", "USSAV", "AEJEA", "SAJED", "NLRTM", "BRSSZ"):
        assert any(p == pod for _, p in lanes), pod
    detail = await api.get(f"shipments/{ships['EXP-0409']['id']}")
    booking = detail["current_booking"]
    assert booking["status"] == "confirmed"
    for cutoff in ("si_cutoff", "vgm_cutoff", "dg_cutoff"):
        assert booking[cutoff], cutoff
    assert detail["containers"][0]["container_number"].startswith("HLX")


async def test_exp_0409_bl_draft_mismatches(api: DemoClient) -> None:
    ships = await shipments(api)
    sid = ships["EXP-0409"]["id"]
    found = (await api.get("discrepancies", shipment_id=sid))["items"]
    by_rule = {d["rule_key"]: d for d in found if d["subject_source"] == "BL_DRAFT"}
    assert by_rule["hs.consistent"]["severity"] == "blocking"
    consignee = by_rule["consignee.consistent"]
    assert any("Rhein Chemie AG" in (s["value"] or "") for s in consignee["sources"])
    assert ships["EXP-0409"]["risk_level"] == "blocking"
    [bl] = (await api.get("documents", shipment_id=sid, document_type_code="BL_DRAFT"))["items"]
    fields = await api.get(f"documents/{bl['id']}/fields")
    values = [f for g in fields["groups"] for f in g["fields"]]
    assert values
    assert all(f["evidence"] for f in values)  # hard rule 5
    generated = (await api.get("generated-documents", shipment_id=sid))["items"]
    assert {g["document_type_code"] for g in generated} >= {"CI", "PL"}


async def test_orders_and_invoice_numbers(api: DemoClient) -> None:
    reqs = {r["ref"] for r in (await api.get("orders/requirements", limit=200))["items"]}
    assert {f"RFQ-{n:04d}" for n in range(229, 236)} <= reqs
    quotes = {q["ref"]: q for q in (await api.get("orders/quotations", limit=200))["items"]}
    assert quotes["QT-26-114"]["status"] == "accepted"
    orders = (await api.get("orders/sales-orders", limit=200))["items"]
    assert "PI/26-27/088" in {o["pi_number"] for o in orders}
    invoices = (await api.get("invoices", limit=200, user="finance"))["items"]
    refs = sorted(i["ref"] for i in invoices)
    assert refs[0] == "INV/26-27/0301"
    assert all(r.startswith("INV/26-27/03") for r in refs)
    buckets = Counter(i["bucket"] for i in invoices if i["status"] != "paid")
    assert {"current", "1_30", "31_60", "61_90", "90_plus"} <= set(buckets)
    statuses = Counter(i["status"] for i in invoices)
    assert statuses["paid"] >= 2
    assert statuses["partially_paid"] == 1


async def test_rfq_email_has_an_ai_analysis(api: DemoClient) -> None:
    reqs = {r["ref"]: r for r in (await api.get("orders/requirements", limit=200))["items"]}
    analysis = await api.get(f"orders/requirements/{reqs['RFQ-0235']['id']}/analysis")
    assert analysis["status"] == "completed"
    assert analysis["fields"]["incoterm"]["evidence"][0]["found"] is True


async def test_inbox_threads(api: DemoClient) -> None:
    threads = (await api.get("inbox/threads", limit=50))["items"]
    held = [t for t in threads if t["held"]]
    assert [t["subject"] for t in held] == ["Updated bank details for remittance"]
    assert "lookalike_domain" in held[0]["risk_flags"]
    bl = next(t for t in threads if (t["subject"] or "").startswith("Draft BL EXP-0409"))
    assert bl["link_status"] == "linked"
    assert any(t["subject"] == "ETA of EXP-0394" and t["channel"] == "email" for t in threads)
    assert all(t["channel"] != "whatsapp" for t in threads)


async def test_approvals_wait_in_every_tab(api: DemoClient) -> None:
    page = await api.get("approvals", limit=200)
    counts = page["counts"]
    for tab in ("all", "deadline_risk", "money", "decisions"):
        assert counts[tab] >= 1, tab
    kinds = {(a["automation"], a["action_type"]) for a in page["items"]}
    assert ("document_check", "request_amendment") in kinds
    assert ("collections", "send_payment_reminder") in kinds
    assert ("freight_quotes", "select_freight_quote") in kinds
    assert ("follow_ups", "send_reminder") in kinds
    assert ("smart_inbox", "send_message") in kinds


async def test_automations_memory_rule_packs_and_tracking(api: DemoClient) -> None:
    automations = {a["key"]: a for a in await api.get("automations")}
    assert automations["smart_inbox"]["policies"]
    assert automations["smart_inbox"]["stats"]["decided"] >= 1
    memory = Counter(m["status"] for m in (await api.get("memory", limit=50))["items"])
    assert memory["confirmed"] >= 2
    assert memory["proposed"] >= 2
    packs = {p["code"] for p in (await api.get("rule-packs", limit=50))["items"]}
    assert {"EU", "GCC", "KR", "US", "_global"} <= packs
    ships = await shipments(api)
    tracked = [s.ref for s in SHIPMENTS if s.tracked]
    for ref in tracked:
        assert ships[ref]["tracks"]["ops"]["state"] == "sailed", ref
        track = await api.get(f"shipments/{ships[ref]['id']}/tracking")
        assert [e["event_code"] for e in track["events"] if e["classifier"] == "ACT"] == [
            "GTIN",
            "LOAD",
            "DEPA",
        ]


async def test_operations_summary_and_payments(api: DemoClient) -> None:
    summary = await api.get("operations/summary")
    assert summary["decisions"]["count"] >= 5
    assert summary["at_risk"]["count"] >= 1
    assert summary["next_cutoffs"]
    receivables = summary["receivables"]
    assert receivables["available"] is True
    assert receivables["overdue_invoices"] >= 3
    payments = (await api.get("payments", limit=50, user="finance"))["items"]
    assert any(p["status"] == "unallocated" for p in payments)


async def test_seeding_again_changes_nothing(demo: list[DemoReport], demo_world: DemoWorld) -> None:
    again = await seed_demo(demo_world.sessions, world=demo_world)
    assert len(again) == len(DEMO_WORKSPACES)
    assert all(r.already_seeded for r in again)
    assert [r.tenant_id for r in again] == [r.tenant_id for r in demo]
    api = demo_world.client(DEMO_ORG)
    assert len(await shipments(api)) == len(SHIPMENTS)


async def test_an_interrupted_run_resumes_with_shipment_details(
    demo: list[DemoReport], demo_world: DemoWorld
) -> None:
    # A resumed run finds the shipments it made before; later steps read their detail
    # (current booking), not the list summary.
    seeder = MeridianSeeder(demo_world)
    seeder.tenant_id = demo[0].tenant_id
    seeder.c = demo_world.client(DEMO_ORG)
    try:
        await seeder._shipments()
    finally:
        await seeder.api.http.aclose()
    assert set(seeder.shipments) == {spec.number for spec in SHIPMENTS}
    assert all("current_booking" in ship for ship in seeder.shipments.values())
    assert len(await shipments(demo_world.client(DEMO_ORG))) == len(SHIPMENTS)


async def test_eu_importer_is_isolated(api: DemoClient, eu: DemoClient) -> None:
    ws = await eu.get("workspace")
    assert (ws["country"], ws["base_currency"], ws["fiscal_year_start_month"]) == ("DE", "EUR", 1)
    imports = (await eu.get("shipments", limit=50))["items"]
    assert {s["trade_direction"] for s in imports} == {"import"}
    assert all(s["ref"].startswith("IMP-") for s in imports)
    meridian = await shipments(api)
    assert not {s["id"] for s in imports} & {s["id"] for s in meridian.values()}
    # Same supplier name in both workspaces, two separate records.
    mine = (await api.get("parties", q="Gujarat Solvents"))["items"]
    theirs = (await eu.get("parties", q="Gujarat Solvents"))["items"]
    assert len(mine) == len(theirs) == 1
    assert mine[0]["id"] != theirs[0]["id"]
    # Meridian's records by id are not found from the other workspace.
    some = meridian["EXP-0409"]["id"]
    r = await eu.http.get(f"/api/v1/shipments/{some}", headers=eu.headers())
    assert r.status_code == 404
    # Meridian's owner (not a member there) can't act in the EU workspace.
    intruder = {"Authorization": f"Bearer fake:{EU_ORG}:{api.prefix}owner"}
    r = await eu.http.get("/api/v1/shipments", headers=intruder)
    assert r.status_code == 403


async def test_margin_floor_is_seeded(api: DemoClient) -> None:
    limits = await api.get("settings/approval-limits")
    assert limits["margin_floor_pct"] == "10.0000"
    assert limits["role_limits"] == []
    assert limits["payment_threshold"] is None


async def test_below_cost_quotation_margin_approval_round_trip(api: DemoClient) -> None:
    # Adds one draft quotation to the session-shared demo workspace: tests that count demo
    # quotations or expect none needing margin approval must not rely on a fresh workspace.
    customer = next(
        p["id"] for p in (await api.get("parties", limit=200))["items"] if "customer" in p["roles"]
    )
    q = await api.post(
        "orders/quotations",
        {
            "customer_id": customer,
            "currency": "USD",
            "incoterm": "FOB",
            "trade_direction": "export",
            "lines": [
                {
                    "description": "Smoke quote line (margin-approval round trip)",
                    "quantity": "10",
                    "unit": "KG",
                    "unit_price": "10",
                    "unit_cost": "12",
                }
            ],
        },
    )
    assert q["margin_approval"]["below_floor"] is True
    assert q["margin_approval"]["required"] is True
    assert q["margin_approval"]["floor_pct"] == "10.0000"
    url = f"orders/quotations/{q['id']}/margin-approval"
    first = await api.call_full(
        "POST",
        url,
        {"decision": "requested", "note": "smoke"},
        headers={"If-Match": f'"{q["version"]}"'},
    )
    requested = first.body
    assert requested["margin_approval"]["status"] == "requested"
    assert first.headers["ETag"] == f'W/"{requested["version"]}"'
    second = await api.call_full(
        "POST",
        url,
        {"decision": "approved", "note": "smoke"},
        headers={"If-Match": f'"{requested["version"]}"'},
    )
    approved = second.body
    assert approved["margin_approval"]["status"] == "approved"
    assert second.headers["ETag"] == f'W/"{approved["version"]}"'
    assert len({first.headers["ETag"], second.headers["ETag"], f'W/"{q["version"]}"'}) == 3
