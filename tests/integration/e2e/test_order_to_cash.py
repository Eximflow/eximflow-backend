"""Order to cash across every module, on the real stack (Postgres with RLS, RustFS, Qdrant, Redis)
with scripted fake models and synthetic data (evals/synth, seed 78: cotton yarn Mundra -> Busan).

RFQ email -> Smart inbox -> requirement analysis -> quotation drafted from price history and
proposed -> approved -> sent through the outbox -> accepted -> sales order + PI -> shipment from the
order -> booking, cut-offs, container -> PI/CI/PL generated -> BL draft arrives by email (attachment
filed under the shipment in RustFS) -> Document reading (ExtractionGraph) -> Document check (HS code
and consignee suffix mismatches) -> correction request in Approvals -> approved with edits ->
outbox -> sent once -> documents settled -> declaration filed -> live tracking (departure, arrival)
moves operations -> commercial invoice -> payment short by bank charges matched -> realisation (IN
pack) through e-BRC issued -> delivered, documents presented -> every status track complete ->
closed (ADR 0071). Another workspace sees none of it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.clients.messaging.fake import FakeMessagingSender
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.s3 import S3Storage
from app.core import clock
from app.core.extraction_constants import ExtractionStatus
from app.core.intake_constants import PRODUCT_INDEX_TIMER, AnalysisStatus, LinkDecision
from app.core.tracking_constants import EventClassifier, LocationRole
from app.services.intake_timers import make_product_index
from app.services.timer_dispatch_service import TimerDispatchService
from app.services.timer_handlers import TimerHandlerRegistry
from evals.suites.extraction.runner import ScriptedProviders
from evals.synth.generate import SynthShipment, generate_shipment
from tests.intake_fixtures import classification, extraction, field
from tests.integration.conftest import Workspace
from tests.integration.e2e.support import (
    API,
    Inbox,
    ai_ctx,
    dispatch,
    get,
    if_match,
    post,
    rows,
)
from tests.integration.extraction.conftest import (
    queued_runs,
    render,
    runner_for,
    use_check_service,
)
from tests.integration.orders_support import QT, SO, sent_quotation
from tests.integration.payments.support import live_lut
from tests.integration.tracking.support import activate, event, ingest

SHIP = f"{API}/shipments"
SEED = 78
BUYER = "purchasing@coralfoods-synth.example"
FORWARDER = "docs@granite-synth.example"
BL_THREAD = "bl-thread-seed-78"


@pytest.fixture(scope="module")
def synth() -> SynthShipment:
    return generate_shipment(
        SEED,
        industry="textiles",
        with_lc=False,
        inject_kinds=["hs_on_bl", "consignee_suffix_on_bl"],
        degrade_share=0,
    )


def at(d: Any, hour: int = 12) -> datetime:
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=UTC)


# ====================================================================== master data


async def master_data(client: httpx.AsyncClient, ws: Workspace, s: SynthShipment) -> dict[str, str]:
    m = s.master
    line = m.lines[0]
    customer = await post(
        client,
        ws,
        f"{API}/parties",
        {
            "legal_name": m.consignee.name,
            "roles": ["customer"],
            "country": m.pod.country,
            "default_currency": "USD",
            "payment_terms_days": 30,
        },
    )
    await post(
        client,
        ws,
        f"{API}/parties/{customer['id']}/contacts",
        {"name": "Min-jun Synthetic", "email": BUYER, "is_primary": True},
    )
    forwarder = await post(
        client,
        ws,
        f"{API}/parties",
        {"legal_name": m.forwarder, "roles": ["freight_forwarder"], "country": m.pol.country},
    )
    contact = await post(
        client,
        ws,
        f"{API}/parties/{forwarder['id']}/contacts",
        {"name": "Ravi Synthetic", "email": FORWARDER, "is_primary": True},
    )
    carrier = await post(
        client,
        ws,
        f"{API}/parties",
        {"legal_name": m.carrier, "roles": ["shipping_line"], "country": "DK"},
    )
    product = await post(
        client,
        ws,
        f"{API}/products",
        {
            "sku": f"YARN-{uuid.uuid4().hex[:5]}",
            "name": line.product.description,
            "category": "textiles",
            "hs_code": line.product.hs_code[:6],
            "unit": "KGM",
        },
    )
    await live_lut(ws)  # the Indian exporter issues its invoice under a live LUT (#60)
    return {
        "customer": customer["id"],
        "forwarder": forwarder["id"],
        "forwarder_contact": contact["id"],
        "carrier": carrier["id"],
        "product": product["id"],
    }


# ====================================================================== the chain


async def test_rfq_email_to_realisation_across_every_module(
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    app: FastAPI,
    synth: SynthShipment,
    s3: S3Storage,
    qdrant: Any,
    queue: FakeTaskQueue,
) -> None:
    m = synth.master
    line = m.lines[0]
    ids = await master_data(client, ws, synth)
    inbox = Inbox(ws, s3, qdrant, queue)
    sender = FakeMessagingSender()
    t0 = clock.now().replace(microsecond=0)

    # ---------------------------------------------------------------- catalogue in Qdrant
    reg = TimerHandlerRegistry()
    reg.register(PRODUCT_INDEX_TIMER, make_product_index(inbox.products))
    fired = await TimerDispatchService(ws.sessions, reg).fire_due(inbox.ctx, now=clock.now())
    assert fired.failed == 0
    hits = await inbox.products().search(inbox.ctx, line.product.description)
    assert [str(h.product_id) for h in hits][:1] == [ids["product"]]

    # Price history: an earlier quotation to this buyer for the same yarn.
    await sent_quotation(
        client,
        ws,
        ids["customer"],
        [
            {
                "product_id": ids["product"],
                "description": line.product.description,
                "quantity": "5000",
                "unit": "KGM",
                "unit_price": "2.4500",
            }
        ],
        currency="USD",
        incoterm="FOB",
        incoterm_place="Mundra",
    )

    # ---------------------------------------------------------------- RFQ email -> analysis
    rfq_text = (
        f"Dear team,\n\nPlease quote 9750 KG {line.product.description}, FOB Mundra to Busan, shipment "
        "December, payment 30 days from BL. We need certificate of origin.\n\nRegards, Min-jun"
    )
    inbox.harness.a.push(
        "intake_classify",
        classification(
            intent="rfq",
            evidence=["Please quote 9750 KG"],
            summary="RFQ for cotton yarn",
            facts=[],
        ),
    )
    inbox.harness.a.push(
        "requirement_extract",
        extraction(
            product=field(value=line.product.description, evidence=line.product.description),
            grade=field("not_stated"),
            quantity=field(amount="9750", unit="KG", evidence="9750 KG"),
            packing=field("not_stated", confidence=0.6),
            incoterm=field(code="FOB", place="Mundra", evidence="FOB Mundra"),
            delivery_window=field(
                earliest="2026-12-01", latest="2026-12-31", evidence="shipment December"
            ),
            payment_terms=field(
                text="30 days from BL",
                days=30,
                method="open_account",
                evidence="30 days from BL",
            ),
            documents_requested=field(
                items=["certificate of origin"], evidence="certificate of origin"
            ),
            destination=field(country="KR", place="Busan", evidence="to Busan"),
        ),
    )
    rfq = await inbox.receive(rfq_text, sender=BUYER, subject="RFQ cotton yarn", sent_at=t0)
    assert rfq.status is AnalysisStatus.COMPLETED
    assert rfq.requirement_id is not None
    analysis = await get(client, ws, f"{API}/orders/requirements/{rfq.requirement_id}/analysis")
    assert analysis["status"] == "completed"
    assert analysis["product_matches"][0]["product_id"] == ids["product"]
    assert analysis["fields"]["incoterm"]["evidence"][0]["found"] is True
    assert analysis["required_documents"]  # from rule packs, with reasons
    quotation_id = analysis["quotation_id"]
    approval_id = analysis["quotation_approval_id"]
    assert quotation_id
    assert approval_id
    quotation = await get(client, ws, f"{QT}/{quotation_id}")
    assert quotation["lines"][0]["unit_price"] == "2.4500"
    assert quotation["total_amount"] == "23887.5000"

    # ---------------------------------------------------------------- approve + send the quote
    pending = await get(client, ws, f"{API}/approvals/{approval_id}")
    assert pending["status"] == "pending"
    assert pending["action_type"] == "send_message"
    assert sender.delivered == {}  # nothing left before a person approved
    await post(client, ws, f"{API}/approvals/{approval_id}/approve", {}, code=200)
    with clock.frozen_at(clock.now() + timedelta(minutes=10)):
        report = await dispatch(ws, sender)
    assert report.sent == 1
    [(_, quote_mail)] = sender.delivered.items()
    assert quote_mail.to == (BUYER,)
    assert quotation["ref"] in (quote_mail.subject or "")

    # ---------------------------------------------------------------- accepted -> SO -> PI
    sent = await post(client, ws, f"{QT}/{quotation_id}/transitions", {"to": "sent"}, code=200)
    assert sent["status"] == "sent"
    accepted = await post(
        client,
        ws,
        f"{QT}/{quotation_id}/accept",
        {"customer_po_number": m.po_number, "payment_method": "open_account"},
    )
    so = accepted["sales_order"]
    assert so["pi_number"].startswith("PI/26-27/")
    so = await post(client, ws, f"{SO}/{so['id']}/transitions", {"to": "confirmed"}, code=200)
    assert so["status"] == "confirmed"
    pi = await post(
        client, ws, f"{API}/documents/generate", {"type": "PI", "sales_order_id": so["id"]}
    )
    assert pi["status"] == "proposed", pi  # finalising it waits in Approvals
    assert pi["approval_id"]
    assert pi["doc_number"] == so["pi_number"]

    # ---------------------------------------------------------------- shipment from the order
    shipment = await post(
        client,
        ws,
        f"{API}/orders/sales-orders/{so['id']}/shipments",
        {"pol": m.pol.locode, "pod": m.pod.locode, "origin_country": m.pol.country},
    )
    sid = shipment["id"]
    assert shipment["sales_order_id"] == so["id"]
    assert shipment["value_amount"] == "23887.5000"
    shipment = await call_patch(
        client,
        ws,
        f"{SHIP}/{sid}",
        shipment["version"],
        {"consignee_text": m.consignee.name, "notify_text": m.notify.name},
    )
    [ship_line] = await get(client, ws, f"{SHIP}/{sid}/lines")
    await call_patch(
        client,
        ws,
        f"{SHIP}/{sid}/lines/{ship_line['id']}",
        ship_line.get("version"),
        {
            "hs_code": line.product.hs_code,
            "packages_count": line.packages,
            "package_type": "BL",
            "net_weight": str(line.net_kg),
            "gross_weight": str(line.gross_kg),
            "weight_unit": "KGM",
        },
    )

    # ---------------------------------------------------------------- booking, cut-offs, box
    etd, eta = at(m.etd), at(m.eta)
    # The scenario's dates are fixed (evals/synth AS_OF 2026-12-01). Book as of a week before sailing,
    # so every T-48/24/6 h cut-off reminder is still in the future whatever today's date is.
    with clock.frozen_at(etd - timedelta(days=7)):
        booking = await post(
            client,
            ws,
            f"{SHIP}/{sid}/bookings",
            {
                "carrier_id": ids["carrier"],
                "forwarder_id": ids["forwarder"],
                "booking_number": m.booking_number,
                "vessel_name": m.vessel,
                "voyage_no": m.voyage,
                "etd": etd.isoformat(),
                "eta": eta.isoformat(),
                "si_cutoff": (etd - timedelta(days=3)).isoformat(),
                "vgm_cutoff": (etd - timedelta(days=2)).isoformat(),
                "cy_cutoff": (etd - timedelta(days=1)).isoformat(),
                "status": "confirmed",
            },
        )
        box = m.containers[0]
        container_payload = {
            "booking_id": booking["id"],
            "container_number": box.number,
            "size_type": box.size_type,
            "seal_numbers": [box.seal],
        }
        container_url = f"{SHIP}/{sid}/containers"
        container = await post(client, ws, container_url, container_payload)
        assert container["container_number"] == box.number
        duplicate = await client.post(container_url, json=container_payload, headers=ws.headers())
        assert duplicate.status_code == 409, duplicate.text
        timers = await rows(
            ws,
            "SELECT count(*) FROM timers WHERE kind = 'shipment.cutoff_reminder' AND subject_id = :id",
            id=uuid.UUID(sid),
        )
        assert timers[0][0] >= 3  # T-48/24/6 h per hard cut-off
        assert (await get(client, ws, f"{SHIP}/{sid}"))["tracks"]["ops"]["state"] == "booked"

    # ---------------------------------------------------------------- CI / PL generated
    generated: dict[str, dict[str, Any]] = {"PI": pi}
    for doc_type in ("CI", "PL"):
        generated[doc_type] = await post(
            client, ws, f"{API}/documents/generate", {"type": doc_type, "shipment_id": sid}
        )
        assert generated[doc_type]["document_id"]
    ci_fields = await get(client, ws, f"{API}/documents/{generated['CI']['document_id']}")
    assert ci_fields["shipment_id"] == sid

    # ---------------------------------------------------------------- BL draft by email
    bl = synth.files["BL_DRAFT"]
    inbox.harness.a.push(
        "intake_classify",
        classification(
            intent="bl_draft",
            evidence=["Please find the draft BL"],
            summary="Draft BL for approval",
            facts=[],
        ),
    )
    received = await inbox.receive(
        f"Dear team,\n\nPlease find the draft BL for {shipment['ref']} / booking "
        f"{m.booking_number} attached for your approval.\n\nRavi",
        sender=FORWARDER,
        subject=f"Draft BL {shipment['ref']}",
        sent_at=t0 + timedelta(hours=1),
        attachments=(("bl-draft.pdf", "application/pdf", bl.pdf),),
        thread=BL_THREAD,
    )
    assert received.link_decision is LinkDecision.AUTO_LINKED
    card = await get(client, ws, f"{API}/inbox/threads")
    [thread] = [t for t in card["items"] if t["shipment_id"] == sid]
    docs = await get(client, ws, f"{API}/documents?shipment_id={sid}&document_type_code=BL_DRAFT")
    [bl_doc] = docs["items"]
    assert bl_doc["received_via_message_id"] == str(received.message_id)
    [(storage_key,)] = await rows(
        ws, "SELECT storage_key FROM documents WHERE id = :id", id=uuid.UUID(bl_doc["id"])
    )
    blob = await s3.get(ai_ctx(ws), storage_key)  # the attachment lives in RustFS
    assert blob == bl.pdf
    assert thread["link_status"] == "linked"

    # ---------------------------------------------------------------- Document reading
    scripted = ScriptedProviders(seed=3, misread_rate=0.0)
    assert await render(ws, s3, bl_doc["id"]) == "rendered"
    before = set(queued_runs(queue))
    r = await client.post(f"{API}/documents/{bl_doc['id']}/extract", headers=ws.headers())
    assert r.status_code == 202, r.text
    [run_id] = [x for x in queued_runs(queue) if x not in before]
    scripted.current = bl
    runner = runner_for(ws, s3, queue, scripted.providers)
    assert await runner.run(ai_ctx(ws), run_id) is ExtractionStatus.SUCCEEDED
    reading = await get(client, ws, f"{API}/documents/{bl_doc['id']}/fields")
    values = {f["key"]: f for g in reading["groups"] for f in g["fields"] if f["row_index"] is None}
    assert values["goods.hs_code"]["value"] != line.product.hs_code
    assert all(f["evidence"] for f in values.values())  # hard rule 5
    assert {f["prompt_version"] for f in values.values()} == {"v1"}

    # ---------------------------------------------------------------- Document check
    use_check_service(app, ws, scripted.providers)
    checked = await post(client, ws, f"{SHIP}/{sid}/ai-check", None, code=200)
    blocking = {
        (d["rule_key"], d["subject_source"])
        for d in checked["check_run"]["discrepancies"]
        if d["severity"] == "blocking"
    }
    assert {("hs.consistent", "BL_DRAFT"), ("consignee.consistent", "BL_DRAFT")} <= blocking
    [correction] = [c for c in checked["corrections"] if c["source"] == "BL_DRAFT"]
    detail = await get(client, ws, f"{SHIP}/{sid}")
    assert detail["risk_level"] == "blocking"

    # ---------------------------------------------------------------- correction approved
    approval = await get(client, ws, f"{API}/approvals/{correction['approval_id']}")
    assert approval["action_type"] == "request_amendment"
    assert approval["recipient"]["party_id"] == ids["forwarder"]
    assert approval["payload"]["attachments"] == [bl_doc["id"]]
    edited = approval["payload"]["body"] + "\n\nPlease send the revised draft today."
    done = await post(
        client,
        ws,
        f"{API}/approvals/{approval['id']}/approve",
        {"edits": {"body": edited}},
        code=200,
    )
    assert done["status"] == "edited_and_approved"
    with clock.frozen_at(clock.now() + timedelta(minutes=10)):
        report = await dispatch(ws, sender)
        again = await dispatch(ws, sender)
    assert report.sent == 1
    assert again.claimed == 0  # sent once
    mails = [msg for msg in sender.delivered.values() if msg.to == (FORWARDER,)]
    [amendment] = mails
    assert amendment.body.endswith("Please send the revised draft today.")
    assert sum(sender.calls.values()) == 2  # the quotation and the amendment, nothing else

    # ---------------------------------------------------------------- corrected BL arrives
    clean = generate_shipment(
        SEED, industry="textiles", with_lc=False, inject_kinds=[], degrade_share=0
    ).files["BL_DRAFT"]
    inbox.harness.a.push(
        "intake_classify",
        classification(
            intent="bl_draft",
            evidence=["revised draft BL"],
            summary="Revised draft BL",
            facts=[],
        ),
    )
    revised = await inbox.receive(
        f"Dear team,\n\nPlease find the revised draft BL for {shipment['ref']} attached.\n\nRavi",
        sender=FORWARDER,
        subject=f"Re: Draft BL {shipment['ref']}",
        sent_at=t0 + timedelta(hours=3),
        attachments=(("bl-draft-rev1.pdf", "application/pdf", clean.pdf),),
        thread=BL_THREAD,
    )
    assert revised.link_decision is LinkDecision.ALREADY_LINKED
    docs = await get(client, ws, f"{API}/documents?shipment_id={sid}&document_type_code=BL_DRAFT")
    [bl_v2] = docs["items"]  # the current version only
    assert bl_v2["version"] == 2
    assert await render(ws, s3, bl_v2["id"]) == "rendered"
    before = set(queued_runs(queue))
    r = await client.post(f"{API}/documents/{bl_v2['id']}/extract", headers=ws.headers())
    assert r.status_code == 202, r.text
    [run_id] = [x for x in queued_runs(queue) if x not in before]
    scripted.current = clean
    assert await runner.run(ai_ctx(ws), run_id) is ExtractionStatus.SUCCEEDED
    rechecked = await post(client, ws, f"{SHIP}/{sid}/ai-check", None, code=200)
    still = {
        (d["rule_key"], d["subject_source"])
        for d in rechecked["check_run"]["discrepancies"]
        if d["severity"] == "blocking" and d["status"] == "open"
    }
    assert not {("hs.consistent", "BL_DRAFT"), ("consignee.consistent", "BL_DRAFT")} & still
    detail = await get(client, ws, f"{SHIP}/{sid}")
    assert detail["open_blocking_discrepancies"] == len(still)

    # ---------------------------------------------------------------- paperwork settled
    reqs = await get(client, ws, f"{SHIP}/{sid}/requirements")
    for code in reqs["outstanding_for_customs"]:
        await post(
            client,
            ws,
            f"{SHIP}/{sid}/requirements/{code}/waive",
            {"reason": "Synthetic E2E: handled outside EximFlow"},
            code=200,
        )
    r = await client.post(
        f"{SHIP}/{sid}/transitions",
        json={"track": "regulatory", "to": "filed"},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    with clock.frozen_at(etd - timedelta(hours=12)):  # cleared the day before sailing
        await post(
            client,
            ws,
            f"{SHIP}/{sid}/milestones",
            {"code": "CUSTOMS_CLEARED", "actual_at": (etd - timedelta(days=1)).isoformat()},
            code=200,
        )

    # ---------------------------------------------------------------- live tracking
    sub = await post(
        client,
        ws,
        f"{SHIP}/{sid}/tracking/subscriptions",
        {"ref_type": "container", "ref_value": box.number},
    )
    await activate(ws, uuid.UUID(sub["id"]))
    origin, dest = m.pol.locode, m.pod.locode
    departed = etd + timedelta(hours=3)
    report_t = await ingest(
        ws,
        uuid.UUID(sub["id"]),
        [
            event("GTIN", etd - timedelta(hours=20), loc=origin, vessel=m.vessel,
                  voyage=m.voyage, container=box.number),
            event("LOAD", etd - timedelta(hours=2), loc=origin, vessel=m.vessel,
                  voyage=m.voyage, container=box.number),
            event("DEPA", departed, loc=origin, vessel=m.vessel, voyage=m.voyage,
                  container=box.number),
        ],
        at=departed + timedelta(hours=1),
    )  # fmt: skip
    # India realises export proceeds: regulatory waits for the e-BRC after sailing.
    assert report_t.transitions == ["ops:sailed", "regulatory:post_shipment"]
    arrived = eta - timedelta(hours=6)
    report_t = await ingest(
        ws,
        uuid.UUID(sub["id"]),
        [
            event("ARRI", arrived, role=LocationRole.DESTINATION, cls=EventClassifier.ACT,
                  loc=dest, vessel=m.vessel, voyage=m.voyage, container=box.number),
        ],
        at=arrived + timedelta(hours=1),
    )  # fmt: skip
    assert report_t.transitions == ["ops:arrived"]
    track = await get(client, ws, f"{SHIP}/{sid}/tracking")
    assert [e["event_code"] for e in track["events"]] == ["GTIN", "LOAD", "DEPA", "ARRI"]
    shipment = await get(client, ws, f"{SHIP}/{sid}")
    assert (shipment["tracks"]["ops"]["state"], shipment["phase"]) == ("arrived", "post_shipment")

    # ---------------------------------------------------------------- invoice -> payment
    invoice = await post(
        client, ws, f"{API}/invoices", {"sales_order_id": so["id"], "shipment_id": sid}
    )
    assert invoice["ref"].startswith("INV/26-27/")
    assert invoice["total_amount"] == "23887.5000"
    payment = await post(
        client,
        ws,
        f"{API}/payments",
        {
            "amount": "23842.50",
            "currency": "USD",
            "value_date": clock.now().date().isoformat(),
            "payer_party_id": ids["customer"],
            "remitter_text": f"{m.consignee.name} {invoice['ref']}",
            "bank_reference": "SYN-UTR-0078",
        },
    )
    suggestions = await get(client, ws, f"{API}/payments/{payment['id']}/suggestions")
    best = suggestions["suggestions"][0]
    assert best["kind"] == "bank_charges"
    assert best["lines"][0]["bank_charges"] == "45.0000"
    allocated = await post(
        client,
        ws,
        f"{API}/payments/{payment['id']}/allocate",
        {
            "lines": [
                {
                    "invoice_id": x["invoice_id"],
                    "amount": x["amount"],
                    "bank_charges": x["bank_charges"],
                }
                for x in best["lines"]
            ]
        },
        code=200,
    )
    assert allocated["invoices"][0]["status"] == "paid"
    assert allocated["payment"]["status"] == "allocated"
    money = (await get(client, ws, f"{SHIP}/{sid}"))["tracks"]["money"]
    assert (money["state"], money["complete"]) == ("paid", False)  # realisation still open

    # ---------------------------------------------------------------- realisation (IN pack)
    [record_id] = allocated["realisation_ids"]
    realisation = await get(client, ws, f"{API}/realisations")
    [rec] = [x for x in realisation["items"] if x["id"] == record_id]
    assert rec["pack_code"] == "IN"
    assert rec["current_stage"] == "payment_received"
    rec = await post(
        client,
        ws,
        f"{API}/realisations/{record_id}/stages",
        {
            "stage": "bank_advice",
            "reference": "FIRA-SYN-0078",
            "declaration_ref": "SB-7800001",
            "declaration_date": (etd - timedelta(days=1)).date().isoformat(),
        },
        code=200,
        headers=if_match(ws.headers(), rec["version"]),
    )
    assert rec["current_stage"] == "bank_advice"
    assert rec["filing_draft"]["fira_number"] == "FIRA-SYN-0078"  # drafted, never filed
    for stage, ref in (("ebrc_filed", "EBRC-F-0078"), ("ebrc_issued", "EBRC-0078")):
        rec = await post(
            client,
            ws,
            f"{API}/realisations/{record_id}/stages",
            {"stage": stage, "reference": ref},
            code=200,
            headers=if_match(ws.headers(), rec["version"]),
        )
    assert rec["status"] == "complete"

    # ---------------------------------------------------------------- every track complete
    shipment = await get(client, ws, f"{SHIP}/{sid}")
    assert shipment["tracks"]["money"]["state"] == "realised"
    assert shipment["tracks"]["regulatory"]["state"] == "complete"
    r = await client.post(
        f"{SHIP}/{sid}/transitions",
        json={"track": "shipment", "to": "closed"},
        headers=ws.headers(),
    )
    assert r.status_code == 409
    assert r.json()["details"]["missing"] == ["track:ops:complete", "track:documents:complete"]
    await post(
        client,
        ws,
        f"{SHIP}/{sid}/milestones",
        {"code": "DELIVERED", "actual_at": clock.now().isoformat()},
        code=200,
    )
    reqs = await get(client, ws, f"{SHIP}/{sid}/requirements")
    for doc in reqs["documents"]:
        if doc["level"] == "mandatory" and doc["status"] not in ("approved", "waived"):
            await post(
                client,
                ws,
                f"{SHIP}/{sid}/requirements/{doc['document_type_code']}/waive",
                {"reason": "Synthetic E2E: presented outside EximFlow"},
                code=200,
            )
    await post(
        client,
        ws,
        f"{SHIP}/{sid}/milestones",
        {"code": "DOCS_TO_BANK", "actual_at": clock.now().isoformat()},
        code=200,
    )
    shipment = await get(client, ws, f"{SHIP}/{sid}")
    assert shipment["phase"] == "ready_to_close"
    r = await client.post(
        f"{SHIP}/{sid}/transitions",
        json={"track": "shipment", "to": "closed"},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    assert r.json()["phase"] == "closed"

    # ---------------------------------------------------------------- isolation
    other = other_ws.headers()
    assert (await get(client, other_ws, f"{SHIP}", headers=other))["items"] == []
    assert (await get(client, other_ws, f"{API}/invoices", headers=other))["items"] == []
    assert (await get(client, other_ws, f"{API}/approvals?status=all", headers=other))[
        "items"
    ] == []
    assert (await client.get(f"{API}/documents/{bl_doc['id']}", headers=other)).status_code == 404


async def call_patch(
    client: httpx.AsyncClient,
    ws: Workspace,
    url: str,
    version: int | None,
    body: dict[str, Any],
) -> Any:
    headers = if_match(ws.headers(), version) if version is not None else ws.headers()
    r = await client.patch(url, json=body, headers=headers)
    assert r.status_code == 200, f"PATCH {url}: {r.text}"
    return r.json()
