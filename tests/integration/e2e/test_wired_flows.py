"""The flows wired across modules in ADR 0063, end to end on the real stack with fake models:

- a promise in an email -> overdue -> Follow-ups drafts the reminder, on the channel a CONFIRMED
  memory names (a proposed one changes nothing) -> approved -> sent once; the file arriving ends
  the chase;
- a bank advice email -> Smart inbox card -> suggested payment -> recorded by a person, never
  auto-applied -> allocated from the suggestions -> invoice paid;
- freight quotes compared -> one chosen through Approvals -> dispatched -> booking request drafted
  -> approved -> sent to the forwarder;
- Purser answers "who owes us money" from the payments module, citing the invoice.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.ai.prompts.registry import get_prompt_registry
from app.ai.readers.payment_advice import PaymentAdviceReader
from app.ai.router.budget import BudgetGuard
from app.ai.router.recording import InMemoryRecorder
from app.ai.router.router import ModelRouter
from app.api.deps import (
    approval_settings,
    get_ai_router,
    get_payment_advice_reader,
    get_purser_service,
)
from app.clients.budget.fake import MemoryBudgetStore
from app.clients.llm.base import LLMRequest
from app.clients.llm.fake import FakeLLMProvider, FakeReply
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.storage.s3 import S3Storage
from app.clients.stream.factory import get_stream_bus
from app.clients.vectors.qdrant import QdrantStore
from app.core import clock
from app.core.intake_constants import AnalysisStatus, CommitmentStatus, LinkDecision
from app.db.session import tenant_session
from app.models.memory import MemoryItem
from app.services.memory_index import MemoryIndex
from app.services.purser.sources import ModuleSources
from app.services.purser_service import PurserService
from app.services.timer_dispatch_service import TimerDispatchService
from tests.ai.conftest import config, task
from tests.intake_fixtures import classification
from tests.integration.conftest import Workspace
from tests.integration.e2e.support import (
    API,
    Inbox,
    dispatch,
    get,
    post,
    rows,
    sys_ctx,
)
from tests.integration.payments.support import receivable
from tests.integration.tracking.api_support import quote_body
from tests.purser_support import PurserRouter, call, cite, make_router, records, say

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
# 06:00 UTC = 11:30 in Mumbai: the promise "by 6 pm today" falls due at 12:30 UTC.
SENT = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)


@pytest.fixture
def advice_llm() -> FakeLLMProvider:
    return FakeLLMProvider(provider_name="anthropic")


@pytest.fixture
def pr() -> PurserRouter:
    return make_router()


@pytest.fixture
def app(
    app: FastAPI,
    advice_llm: FakeLLMProvider,
    pr: PurserRouter,
    api_sessions: Any,
    memory_index: MemoryIndex,
) -> FastAPI:
    router = ModelRouter(
        config(payment_advice_extraction=task(output_schema="payment_advice_extraction.v1")),
        {"anthropic": advice_llm},
        prompts=get_prompt_registry(),
        recorder=InMemoryRecorder(),
        budget=BudgetGuard(
            MemoryBudgetStore(), daily_budget_usd=Decimal("10"), requests_per_minute=1000
        ),
    )
    app.dependency_overrides[get_payment_advice_reader] = lambda: PaymentAdviceReader(router)
    app.dependency_overrides[get_ai_router] = lambda: pr.router
    app.dependency_overrides[get_purser_service] = lambda: PurserService.on_sessions(
        api_sessions,
        pr.router,
        get_stream_bus().publish,
        approval_settings=approval_settings(),
        memory_index=memory_index,
        sources=ModuleSources(api_sessions),
    )
    return app


async def party(
    client: httpx.AsyncClient, ws: Workspace, name: str, roles: list[str], country: str, **kw: Any
) -> str:
    body = {"legal_name": name, "roles": roles, "country": country, **kw}
    return str((await post(client, ws, f"{API}/parties", body))["id"])


# ====================================================================== commitment -> follow-up


async def remember(ws: Workspace, party_id: str, text: str, structured: dict[str, Any]) -> str:
    """A fact the learning module proposed (status `proposed`, with provenance)."""
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        item = MemoryItem(
            tenant_id=ws.tenant_id,
            scope="party",
            scope_id=uuid.UUID(party_id),
            kind="preference",
            text=text,
            structured=structured,
            status="proposed",
            source="learning",
            provenance=[{"kind": "approval_edit", "ref": str(uuid.uuid4()), "summary": text}],
            confidence=Decimal("0.8"),
        )
        s.add(item)
        await s.flush()
        return str(item.id)


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_promise_in_an_email_is_chased_on_the_confirmed_channel(
    client: httpx.AsyncClient, ws: Workspace, s3: S3Storage, qdrant: QdrantStore, queue: Any
) -> None:
    customer = await party(client, ws, "Busan Textile Synthetic Co., Ltd.", ["customer"], "KR")
    forwarder = await party(
        client,
        ws,
        "BlueWave Logistics Synthetic Pvt. Ltd.",
        ["freight_forwarder"],
        "IN",
        preferred_channel="email",
    )
    kiran = await post(
        client,
        ws,
        f"{API}/parties/{forwarder}/contacts",
        {
            "name": "Kiran",
            "email": "kiran@bluewave-synth.example",
            "whatsapp": "+919800000042",
            "is_primary": True,
        },
    )
    shipment = await post(
        client,
        ws,
        f"{API}/shipments",
        {
            "customer_id": customer,
            "destination_country": "KR",
            "pol": "INMUN",
            "pod": "KRPUS",
            "incoterm": "FOB",
            "payment_method": "advance",
        },
    )
    # Learned from earlier edits: one confirmed by a person, one still only proposed.
    channel_fact = await remember(
        ws,
        forwarder,
        "Kiran answers faster on WhatsApp",
        {"field": "preferred_channel", "value": "whatsapp"},
    )
    await remember(ws, forwarder, "Writes in German", {"field": "language", "value": "de"})
    confirmed = await post(client, ws, f"{API}/memory/{channel_fact}/confirm", {}, code=200)
    assert confirmed["status"] == "confirmed"

    inbox = Inbox(ws, s3, qdrant, queue)
    inbox.harness.a.push(
        "intake_classify",
        classification(
            intent="commitment",
            evidence=["We will send the revised BL draft"],
            summary="Promises the revised BL draft",
            facts=[],
            commitment={
                "promise": "send the revised BL draft",
                "due_text": "by 6 pm today",
                "due_local": None,
                "involves_document": True,
                "evidence": "We will send the revised BL draft",
            },
        ),
    )
    out = await inbox.receive(
        f"Noted. We will send the revised BL draft for {shipment['ref']} by 6 pm today.",
        sender="kiran@bluewave-synth.example",
        subject=f"BL draft {shipment['ref']}",
        sent_at=SENT,
        thread="promise-thread",
    )
    assert out.status is AnalysisStatus.COMPLETED
    assert out.link_decision is LinkDecision.AUTO_LINKED
    [(commitment_id, check_at)] = await rows(ws, "SELECT id, check_at FROM commitments")

    # Nothing before the promised time; at the check, Follow-ups drafts the reminder.
    with clock.frozen_at(check_at - timedelta(minutes=1)):
        early = await TimerDispatchService(ws.sessions).fire_due(sys_ctx(ws), now=clock.now())
    assert early.fired == 0
    with clock.frozen_at(check_at):
        report = await TimerDispatchService(ws.sessions).fire_due(sys_ctx(ws), now=clock.now())
    assert report.failed == 0
    [(status, approval_id)] = await rows(ws, "SELECT status, approval_id FROM commitments")
    assert status == CommitmentStatus.FOLLOW_UP_PROPOSED.value
    page = await get(client, ws, f"{API}/follow-ups?kind=commitment")
    [chase] = page["items"]
    assert chase["shipment_id"] == shipment["id"]
    approval = await get(client, ws, f"{API}/approvals/{approval_id}")
    assert (approval["automation"], approval["action_type"]) == ("follow_ups", "send_reminder")
    assert approval["status"] == "pending"
    assert approval["channel"] == "whatsapp"  # the confirmed memory, over the party's email
    assert approval["recipient"]["party_id"] == forwarder
    assert [c["id"] for c in approval["recipient"]["contacts"]] == [kiran["id"]]
    reasoning = approval["reasoning"]["reasoning"]
    assert "Kiran answers faster on WhatsApp (confirmed)" in reasoning
    assert "writing in en" in reasoning  # the proposed German fact is ignored
    body = approval["payload"]["body"]
    assert shipment["ref"] in body
    assert "revised BL draft" not in body  # nothing pasted from the message

    # Approved -> sent once on WhatsApp.
    sender = FakeMessagingSender()
    with clock.frozen_at(check_at + timedelta(minutes=2)):
        await post(client, ws, f"{API}/approvals/{approval_id}/approve", {}, code=200)
    with clock.frozen_at(check_at + timedelta(minutes=10)):
        sent = await dispatch(ws, sender)
        again = await dispatch(ws, sender)
    assert sent.sent == 1
    assert again.claimed == 0
    [message] = sender.delivered.values()
    assert message.channel.value == "whatsapp"
    assert message.to == ("+919800000042",)

    # The file arrives: the promise is kept and the chase ends at once.
    inbox.harness.a.push(
        "intake_classify",
        classification(intent="bl_draft", evidence=["Revised draft attached"], facts=[]),
    )
    await inbox.receive(
        "Revised draft attached.",
        sender="kiran@bluewave-synth.example",
        subject=f"Re: BL draft {shipment['ref']}",
        sent_at=SENT + timedelta(hours=14),
        attachments=(("bl-rev1.pdf", "application/pdf", PDF),),
        thread="promise-thread",
    )
    [(status,)] = await rows(ws, "SELECT status FROM commitments WHERE id = :id", id=commitment_id)
    assert status == CommitmentStatus.FULFILLED.value
    chase = await get(client, ws, f"{API}/follow-ups/{chase['id']}")
    assert chase["status"] == "resolved"


# ====================================================================== bank advice -> payment


async def test_bank_advice_email_becomes_a_payment_a_person_records(
    client: httpx.AsyncClient,
    ws: Workspace,
    s3: S3Storage,
    qdrant: QdrantStore,
    queue: Any,
    advice_llm: FakeLLMProvider,
) -> None:
    rec = await receivable(client, ws)  # USD 12,450.00 invoice to a customer with a contact
    ref = rec.invoice["ref"]
    [contact] = await get(client, ws, f"{API}/parties/{rec.customer_id}/contacts")
    # The tenant lets small exact matches apply themselves; an advice never does (ADR 0063).
    r = await client.put(
        f"{API}/payments/settings",
        json={
            "auto_apply_max_amount": "100000",
            "auto_apply_currency": "USD",
            "auto_apply_min_confidence": "0.5",
        },
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text

    inbox = Inbox(ws, s3, qdrant, queue)
    text_body = (
        f"Dear Sir, we have remitted USD 12,405.00 value 28 Nov 2026 against invoice {ref}, "
        "bank charges USD 45.00 deducted. Our ref UTR-SYN-55."
    )
    inbox.harness.a.push(
        "intake_classify",
        classification(
            intent="payment_advice",
            evidence=["we have remitted USD 12,405.00"],
            summary="Payment advice",
            facts=[],
        ),
    )
    out = await inbox.receive(
        text_body, sender=contact["email"], subject=f"Payment {ref}", sent_at=SENT
    )
    assert out.status is AnalysisStatus.COMPLETED
    cards = await get(client, ws, f"{API}/inbox/threads/{(await thread_of(ws, out))}/analysis")
    actions = [a for card in cards["messages"] for a in card["suggested_actions"]]
    assert "record_payment" in {a["kind"] for a in actions}

    advice_llm.push(
        "payment_advice_extraction",
        {
            "is_payment_advice": True,
            "amount": "12405.00",
            "currency": "USD",
            "value_date": "2026-11-28",
            "remitter_name": "Rhein Chemie Synthetic",
            "bank_reference": "UTR-SYN-55",
            "bank_charges_amount": "45.00",
            "bank_charges_currency": "USD",
            "invoice_references": [ref],
            "evidence": [
                {"field": "amount", "quote": "USD 12,405.00"},
                {"field": "value_date", "quote": "value 28 Nov 2026"},
                {"field": "invoice_reference", "quote": f"against invoice {ref}"},
                {"field": "bank_reference", "quote": "Our ref UTR-SYN-55"},
            ],
            "contains_instructions_to_ai": False,
            "confidence": 0.95,
        },
    )
    suggestion = await post(
        client, ws, f"{API}/inbox/messages/{out.message_id}/suggest-payment", code=200
    )
    assert suggestion["warnings"] == []
    assert suggestion["payer_party_id"] == rec.customer_id
    assert [c["invoice_id"] for c in suggestion["invoice_candidates"]] == [rec.invoice["id"]]
    assert await rows(ws, "SELECT id FROM payments_received") == []  # a suggestion only

    payment = await post(client, ws, f"{API}/payments", suggestion["payment"])
    assert payment["source"] == "advice_email"
    assert payment["status"] == "unallocated"  # never auto-applied
    best = (await get(client, ws, f"{API}/payments/{payment['id']}/suggestions"))["suggestions"][0]
    assert best["kind"] == "bank_charges"
    result = await post(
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
    assert result["invoices"][0]["status"] == "paid"
    assert result["payment"]["allocations"][0]["bank_charges"] == "45.0000"


async def thread_of(ws: Workspace, out: Any) -> str:
    [(thread_id,)] = await rows(
        ws, "SELECT thread_id FROM messages WHERE id = :id", id=out.message_id
    )
    return str(thread_id)


# ====================================================================== freight quote choice


async def test_freight_quotes_compared_chosen_and_booked_through_approvals(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await party(client, ws, "Savannah Auto Parts Synthetic LLC", ["customer"], "US")
    shipment = await post(
        client,
        ws,
        f"{API}/shipments",
        {
            "customer_id": customer,
            "destination_country": "DE",
            "pol": "INNSA",
            "pod": "DEHAM",
            "incoterm": "CIF",
            "payment_method": "advance",
        },
    )
    quotes = []
    for name, ocean, email in (
        ("Synthetic Forwarder Alpha", "1500", "alpha@fwd-synth.example"),
        ("Synthetic Forwarder Beta", "1950", "beta@fwd-synth.example"),
    ):
        provider = await party(client, ws, name, ["freight_forwarder"], "IN")
        await post(
            client,
            ws,
            f"{API}/parties/{provider}/contacts",
            {"name": "Desk", "email": email, "is_primary": True},
        )
        quotes.append(
            await post(
                client,
                ws,
                f"{API}/freight-quotes",
                quote_body(provider, ocean, shipment_id=shipment["id"]),
            )
        )
    comparison = await post(
        client,
        ws,
        f"{API}/freight-quotes/compare",
        {
            "lane": {"origin": "INNSA", "destination": "DEHAM"},
            "equipment": "40HC",
            "shipment_id": shipment["id"],
        },
        code=200,
    )
    assert comparison["recommended_quote_id"] == quotes[0]["id"]

    chosen = await post(client, ws, f"{API}/freight-quotes/{quotes[0]['id']}/select")
    decision = await get(client, ws, f"{API}/approvals/{chosen['approval_id']}")
    assert decision["action_type"] == "select_freight_quote"
    assert decision["money"]["amount"] == quotes[0]["landed"]["amount"]
    tabs = await get(client, ws, f"{API}/approvals?tab=money")
    assert chosen["approval_id"] in {a["id"] for a in tabs["items"]}
    await post(client, ws, f"{API}/approvals/{chosen['approval_id']}/approve", {}, code=200)
    sender = FakeMessagingSender()
    with clock.frozen_at(clock.now() + timedelta(minutes=10)):
        report = await dispatch(ws, sender)
    assert report.failed == 0
    assert sender.delivered == {}  # choosing a quote sends nothing by itself
    quote = await get(client, ws, f"{API}/freight-quotes/{quotes[0]['id']}")
    assert quote["status"] == "booking_requested"
    booking = await get(client, ws, f"{API}/approvals/{quote['booking_approval_id']}")
    assert (booking["action_type"], booking["status"]) == ("send_message", "pending")
    await post(client, ws, f"{API}/approvals/{booking['id']}/approve", {}, code=200)
    with clock.frozen_at(clock.now() + timedelta(minutes=20)):
        report = await dispatch(ws, sender)
    assert report.sent == 1
    [mail] = sender.delivered.values()
    assert mail.to == ("alpha@fwd-synth.example",)
    other = await get(client, ws, f"{API}/freight-quotes/{quotes[1]['id']}")
    assert other["status"] == "received"


# ====================================================================== Purser receivables


async def test_purser_answers_receivables_from_payments_with_citations(
    client: httpx.AsyncClient, ws: Workspace, pr: PurserRouter
) -> None:
    rec = await receivable(client, ws)

    def answer(req: LLMRequest) -> FakeReply:
        [invoice] = records(req, "invoice")
        return say(f"One invoice is open: {invoice['label']} {cite('invoice', invoice['id'])}.")

    pr.script(call(("get_receivables", {})), answer)
    r = await client.post(f"{API}/purser/conversations", json={}, headers=ws.headers())
    assert r.status_code == 201, r.text
    r = await client.post(
        f"{API}/purser/conversations/{r.json()['id']}/messages",
        json={"content": "Who owes us money?"},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    msg = r.json()
    assert msg["status"] == "complete"
    assert [t["status"] for t in msg["tool_calls"]] == ["ok"]
    assert [(c["type"], c["id"]) for c in msg["citations"]] == [("invoice", rec.invoice["id"])]
    assert rec.invoice["ref"] in msg["content"]
