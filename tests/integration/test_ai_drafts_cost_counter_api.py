# ruff: noqa: F811
"""Draft with AI part 2 (#878, ADR 0456): a supplier's quote drafted as a quotation's cost sheet,
the buyer's email as their response, and a credit note drafted from a receipt. Real database,
fake model: line ids from the quotation, amounts through the amount guard, the short-payment
amount from the invoice's record; nothing is written to the record; AI off, tenant isolation,
permissions and cost visibility."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.ai.drafts.kinds import CostSheetDraftForm
from app.clients.llm.fake import FakeLLMProvider
from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from app.models.payments import InvoiceNote
from app.models.sales import QuotationCostSheet, QuotationResponse
from app.schemas.payments import InvoiceNoteCreate
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.orders_support import (
    QT,
    Master,
    create_quotation,
    if_match,
    line,
    product,
    sent_quotation,
)
from tests.integration.payments.money_support import allocate, undo
from tests.integration.payments.support import payment, receivable
from tests.integration.platform_access.support import (
    SALES_NO_COSTS,
    create_role,
    member_with_role,
)
from tests.integration.sales.support import ok, problem
from tests.integration.test_ai_drafts_api import (  # noqa: F401 - fixtures
    API,
    URL,
    app,
    by_path,
    count,
    deployment,
    document,
    draft,
    drafts_of,
    fake_llm,
    fld,
    m,
    missing_of,
    output,
    storage,
    validates,
)

TASK = "form_draft_text"
QUOTE = (
    "Sorbitol 70%: USD 1,180.00 per MT, packing in HDPE drums USD 42.50 per MT; "
    "Glycerine IP: USD 760 per MT"
)
EMAIL = "Line 1 Sorbitol OK. Glycerine: we can take 15 MT at USD 720/MT. Packing as quoted."
RECEIPT_TEXT = "We deducted 250 for the late delivery, as agreed"


def quote_output() -> dict[str, Any]:
    return output(
        fld("lines.0.product", "Sorbitol 70%", "Sorbitol 70%", "text"),
        fld("lines.0.unit_cost", "1,180.00", "USD 1,180.00 per MT", "text", conf=0.99),
        fld("lines.0.packing_cost", "42.50", "packing in HDPE drums USD 42.50 per MT", "text"),
        fld("lines.0.cost_currency", "USD", "USD 1,180.00 per MT", "text"),
        fld("lines.1.product", "Glycerine IP", "Glycerine IP", "text"),
        fld("lines.1.unit_cost", "760", "USD 760 per MT", "text"),
    )


def email_output() -> dict[str, Any]:
    return output(
        fld("lines.0.product", "Sorbitol", "Sorbitol", "text"),
        fld("lines.0.decision", "accepted", "Line 1 Sorbitol OK", "text"),
        fld("lines.1.product", "Glycerine", "Glycerine", "text"),
        fld("lines.1.decision", "counter", "we can take 15 MT at USD 720/MT", "text"),
        fld("lines.1.counter_unit_price", "720", "USD 720/MT", "text"),
        fld("lines.1.counter_quantity", "15", "we can take 15 MT", "text"),
    )


def receipt_output() -> dict[str, Any]:
    quote = "We deducted 250 for the late delivery"
    return output(
        fld("kind", "credit", quote, "text"),
        fld("amount", "250", quote, "text"),
        fld("tax_amount", "250", quote, "text"),
        fld("reason", "the late delivery", "for the late delivery", "text"),
    )


def body(kind: str, subject: tuple[str, Any] | None, text: str) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": kind, "source": {"text": text}}
    if subject is not None:
        out["subject"] = {"type": subject[0], "id": str(subject[1])}
    return out


async def quotation(
    client: httpx.AsyncClient, ws: Workspace, m: Master, *, sent: bool = False
) -> dict[str, Any]:
    """A USD quotation for two catalogue products: Sorbitol 70% and Glycerine IP."""
    sor = await product(client, ws, "SOR-70-878", "Sorbitol")
    gly = await product(client, ws, "GLY-IP-878", "Glycerine")
    lines = [
        line(sor, qty="20", price="1.4000", description="Sorbitol 70%"),
        line(gly, qty="10", price="0.9000", description="Glycerine IP"),
    ]
    make = sent_quotation if sent else create_quotation
    return await make(client, ws, m.customer, lines)


async def short_receipt(
    client: httpx.AsyncClient, ws: Workspace, received: str = "9750.00"
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A USD 10,000.00 invoice and a receipt allocated to it (USD 9,750.00 by default)."""
    rec = await receivable(client, ws, price="10.0000")
    p = await payment(client, ws, received)
    result = await allocate(client, ws, p["id"], rec.invoice["id"], received)
    return rec.invoice, result["payment"]


# ---------------------------------------------------------------- AC1


async def test_ac1_cost_sheet_draft_writes_nothing(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master
) -> None:
    q = await quotation(client, ws, m)
    fake_llm.push(TASK, quote_output())
    out = await ok(await draft(client, ws, body("cost_sheet", ("quotation", q["id"]), QUOTE)))
    f = by_path(out)
    assert f["lines.0.quotation_line_id"]["value"] == q["lines"][0]["id"]
    assert f["lines.1.quotation_line_id"]["value"] == q["lines"][1]["id"]
    ev = f["lines.0.quotation_line_id"]["evidence"][0]
    assert (ev["kind"], ev["record_type"], ev["record_id"]) == ("record", "quotation", q["id"])
    assert ev["source_label"] == f"Quotation {q['ref']}, line 1"
    assert f["lines.0.description"]["value"] == "Sorbitol 70%"
    assert f["lines.1.description"]["value"] == "Glycerine IP"
    assert Decimal(f["lines.0.unit_cost"]["value"]) == Decimal("1180")
    assert Decimal(f["lines.0.packing_cost"]["value"]) == Decimal("42.5")
    assert Decimal(f["lines.1.unit_cost"]["value"]) == Decimal("760")
    assert f["lines.0.cost_currency"]["value"] == "USD"
    for path, x in f.items():
        amount = path.endswith(("unit_cost", "packing_cost"))
        assert x["from_source"] is amount, path
        if amount:
            assert x["confidence"] <= 0.7
    assert not any("product_id" in p for p in f)
    validates(CostSheetDraftForm, {}, out)
    # Nothing is written: the person saves the cost sheet.
    assert await count(ws, QuotationCostSheet) == 0
    assert len(await drafts_of(ws)) == 1
    # The drafted lines save through the manual route as they are.
    lines = [
        {
            k: f[f"lines.{n}.{k}"]["value"]
            for k in ("quotation_line_id", "unit_cost", "packing_cost", "cost_currency")
            if f"lines.{n}.{k}" in f
        }
        for n in (0, 1)
    ]
    r = await client.put(
        f"{QT}/{q['id']}/cost-sheet",
        json={"margin_pct": "10", "lines": lines},
        headers=if_match(ws, 0),
    )
    assert r.status_code == 200, r.text


async def test_counter_offer_from_the_buyer_email(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master
) -> None:
    q = await quotation(client, ws, m, sent=True)
    fake_llm.push(TASK, email_output())
    out = await ok(await draft(client, ws, body("counter_offer", ("quotation", q["id"]), EMAIL)))
    f = by_path(out)
    assert f["lines.0.line_id"]["value"] == q["lines"][0]["id"]
    assert f["lines.1.line_id"]["value"] == q["lines"][1]["id"]
    assert f["lines.0.decision"]["value"] == "accepted"
    assert f["lines.1.decision"]["value"] == "counter"
    assert Decimal(f["lines.1.counter_unit_price"]["value"]) == Decimal("720")
    assert f["lines.1.counter_unit_price"]["from_source"] is True
    assert f["lines.1.counter_quantity"]["from_source"] is False
    assert await count(ws, QuotationResponse) == 0
    lines = [
        {
            k: f[f"lines.{n}.{k}"]["value"]
            for k in ("line_id", "decision", "counter_unit_price", "counter_quantity")
            if f"lines.{n}.{k}" in f
        }
        for n in (0, 1)
    ]
    r = await client.post(f"{QT}/{q['id']}/responses", json={"lines": lines}, headers=ws.headers())
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------- AC4


async def test_ac4_credit_note_from_a_receipt(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    invoice, receipt = await short_receipt(client, ws)
    fake_llm.push(TASK, receipt_output())
    out = await ok(
        await draft(client, ws, body("credit_note", ("payment", receipt["id"]), RECEIPT_TEXT))
    )
    f = by_path(out)
    amount = f["amount"]
    assert Decimal(amount["value"]) == Decimal("250")
    assert amount["display"] == "USD 250.00"
    assert amount["from_source"] is False
    assert amount["confidence"] == 1.0
    ev = amount["evidence"][0]
    assert (ev["kind"], ev["record_type"], ev["record_id"]) == ("record", "invoice", invoice["id"])
    assert ev["source_label"] == f"Outstanding on invoice {invoice['ref']}"
    assert f["kind"]["value"] == "credit"
    assert f["reason"]["value"] == "the late delivery"
    assert "tax_amount" not in f
    assert "tax_amount" not in missing_of(out)
    validates(InvoiceNoteCreate, {}, out)
    assert await count(ws, InvoiceNote) == 0
    rows = await drafts_of(ws)
    assert [(r.kind, r.subject_type, str(r.subject_id)) for r in rows] == [
        ("credit_note", "payment", receipt["id"])
    ]
    # The drafted values save on the invoice the evidence names.
    payload = {x["path"]: x["value"] for x in out["fields"]}
    r = await client.post(
        f"{API}/invoices/{ev['record_id']}/notes", json=payload, headers=ws.headers()
    )
    assert r.status_code == 201, r.text
    # A receipt that settles its invoice in full leaves no short payment.
    _, settled = await short_receipt(client, ws, "10000.00")
    fake_llm.push(TASK, receipt_output())
    out = await ok(
        await draft(client, ws, body("credit_note", ("payment", settled["id"]), RECEIPT_TEXT))
    )
    assert "amount" not in by_path(out)
    assert missing_of(out)["amount"] == "no_short_payment"


async def test_ac4_receipt_needs_one_invoice(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    # No allocation at all.
    unmatched = await payment(client, ws, "500.00")
    # Allocated to two invoices.
    one = await receivable(client, ws, price="10.0000")
    two = await receivable(client, ws, price="10.0000")
    split = await payment(client, ws, "8000.00")
    await allocate(client, ws, split["id"], one.invoice["id"], "4000.00")
    await allocate(client, ws, split["id"], two.invoice["id"], "4000.00")
    # Allocated once, then reversed: the reversed allocation doesn't count.
    three = await receivable(client, ws, price="10.0000")
    undone = await payment(client, ws, "9750.00")
    result = await allocate(client, ws, undone["id"], three.invoice["id"], "9750.00")
    await undo(client, ws, result["payment"], result["payment"]["allocations"][0]["id"])
    for receipt in (unmatched, split, undone):
        r = await draft(client, ws, body("credit_note", ("payment", receipt["id"]), RECEIPT_TEXT))
        problem(r, 422, "receipt_needs_one_invoice")
    assert fake_llm.calls == []
    assert await drafts_of(ws) == []


# ---------------------------------------------------------------- AC6


async def test_ac6_kinds_listed_and_ai_off(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master
) -> None:
    r = await client.get(f"{URL}/kinds", headers=ws.headers())
    assert r.status_code == 200, r.text
    by_kind = {k["kind"]: [f["path"] for f in k["fields"]] for k in r.json()}
    assert by_kind["cost_sheet"] == [
        "lines.*.quotation_line_id",
        "lines.*.description",
        "lines.*.unit_cost",
        "lines.*.packing_cost",
        "lines.*.cost_currency",
    ]
    assert by_kind["counter_offer"] == [
        "note",
        "lines.*.line_id",
        "lines.*.description",
        "lines.*.decision",
        "lines.*.counter_unit_price",
        "lines.*.counter_quantity",
        "lines.*.note",
    ]
    labels = {k["kind"]: k["label"] for k in r.json()}
    assert labels["cost_sheet"] == "Cost sheet"
    assert labels["counter_offer"] == "Buyer's response"
    q = await quotation(client, ws, m, sent=True)
    feature = f"{API}/ai/features/form_drafts"
    await ok(await client.put(feature, json={"enabled": False}, headers=ws.headers()))
    for kind, text in (("cost_sheet", QUOTE), ("counter_offer", EMAIL)):
        problem(
            await draft(client, ws, body(kind, ("quotation", q["id"]), text)),
            409,
            "ai_feature_disabled",
        )
    assert fake_llm.calls == []
    assert await drafts_of(ws) == []
    # The manual twins still work.
    sheet = {
        "margin_pct": "10",
        "lines": [{"quotation_line_id": q["lines"][0]["id"], "unit_cost": "1180.00"}],
    }
    r = await client.put(f"{QT}/{q['id']}/cost-sheet", json=sheet, headers=if_match(ws, 0))
    assert r.status_code == 200, r.text
    answer = {"lines": [{"line_id": q["lines"][0]["id"], "decision": "accepted"}]}
    r = await client.post(f"{QT}/{q['id']}/responses", json=answer, headers=ws.headers())
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------- AC7


async def test_ac7_other_tenant_404(
    client: httpx.AsyncClient,
    ws: Workspace,
    make_workspace: WorkspaceFactory,
    storage: FakeStorage,
    fake_llm: FakeLLMProvider,
    m: Master,
) -> None:
    other = await make_workspace()
    their_q = await create_quotation(client, other, await _customer(client, other), [line(None)])
    _, their_receipt = await short_receipt(client, other)
    their_doc = await document(client, other, storage, QUOTE.split("; "))
    bodies = [
        body("cost_sheet", ("quotation", their_q["id"]), QUOTE),
        body("counter_offer", ("quotation", their_q["id"]), EMAIL),
        body("credit_note", ("payment", their_receipt["id"]), RECEIPT_TEXT),
        {"kind": "cost_sheet", "source": {"document_id": their_doc}},
        {"kind": "counter_offer", "source": {"document_id": their_doc}},
    ]
    for b in bodies:
        r = await draft(client, ws, b)
        assert r.status_code == 404, (b, r.text)
    assert fake_llm.calls == []
    assert await drafts_of(ws) == []
    assert await drafts_of(other) == []


async def _customer(client: httpx.AsyncClient, ws: Workspace) -> str:
    from tests.integration.orders_support import party

    return await party(client, ws, "Other Tenant Buyer Synthetic", ["customer"])


# ---------------------------------------------------------------- AC8


async def test_ac8_permissions_and_costs(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master
) -> None:
    q = await quotation(client, ws, m)
    _, receipt = await short_receipt(client, ws)
    sheet = body("cost_sheet", ("quotation", q["id"]), QUOTE)
    answer = body("counter_offer", ("quotation", q["id"]), EMAIL)
    viewer = await ws.add_member(Role.VIEWER)
    finance = await ws.add_member(Role.FINANCE)  # no trade:write
    for headers in (viewer, finance):
        for b in (sheet, answer):
            r = await client.post(URL, json=b, headers=headers)
            assert r.status_code == 403, r.text
    # trade:write but costs hidden: no cost sheet, before anything is read.
    no_costs = await member_with_role(client, ws, await create_role(client, ws))
    problem(await client.post(URL, json=sheet, headers=no_costs), 403, "costs_hidden")
    assert fake_llm.calls == []
    # Sales may not draft a credit note (finance:write), from a receipt either.
    sales = await ws.add_member(Role.SALES)
    r = await client.post(
        URL, json=body("credit_note", ("payment", receipt["id"]), RECEIPT_TEXT), headers=sales
    )
    assert r.status_code == 403, r.text
    assert fake_llm.calls == []
    assert await drafts_of(ws) == []
    # The same hidden-costs role may draft the buyer's response.
    fake_llm.push(TASK, email_output())
    r = await client.post(URL, json=answer, headers=no_costs)
    assert r.status_code == 200, r.text
    assert SALES_NO_COSTS["hidden_fields"][0] == {"field_class": "cost"}


# ---------------------------------------------------------------- #1093: rows by line id


def _single_line_output(kind: str) -> dict[str, Any]:
    """A quote or reply that covers only the quotation's second line (Glycerine), as draft line 0."""
    if kind == "cost_sheet":
        return output(
            fld("lines.0.product", "Glycerine IP", "Glycerine IP", "text"),
            fld("lines.0.unit_cost", "760", "USD 760 per MT", "text"),
        )
    return output(
        fld("lines.0.product", "Glycerine", "Glycerine", "text"),
        fld("lines.0.decision", "counter", "we can take 15 MT at USD 720/MT", "text"),
        fld("lines.0.counter_unit_price", "720", "USD 720/MT", "text"),
    )


SINGLE_TEXT = {
    "cost_sheet": "Glycerine IP: USD 760 per MT",
    "counter_offer": "Glycerine: we can take 15 MT at USD 720/MT",
}
LINE_FIELD = {
    "cost_sheet": ("quotation_line_id", "unit_cost"),
    "counter_offer": ("line_id", "decision"),
}


async def _by_row(
    client: httpx.AsyncClient,
    ws: Workspace,
    fake_llm: FakeLLMProvider,
    m: Master,
    kind: str,
    rows: dict[int, str],
) -> dict[str, Any]:
    """Draft the one-line source (quotation line 2) against a form whose rows are given as
    {row index: "<quotation line number>:<filled|empty>"}; a row with no entry is blank."""
    q = await quotation(client, ws, m, sent=kind == "counter_offer")
    key, value = LINE_FIELD[kind]
    current_rows: list[dict[str, Any]] = []
    for i in range(max(rows) + 1):
        spec = rows.get(i)
        if spec is None:
            current_rows.append({})
            continue
        number, state = spec.split(":")
        row: dict[str, Any] = {key: q["lines"][int(number) - 1]["id"]}
        if state == "filled":
            row[value] = "5" if kind == "cost_sheet" else "accepted"
        current_rows.append(row)
    fake_llm.push(TASK, _single_line_output(kind))
    req = body(kind, ("quotation", q["id"]), SINGLE_TEXT[kind])
    req["current"] = {"lines": current_rows}
    return by_path(await ok(await draft(client, ws, req)))


@pytest.mark.parametrize("kind", ["cost_sheet", "counter_offer"])
async def test_ac1_ac4_offer_targets_the_row_of_its_line_id(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master, kind: str
) -> None:
    # Row 0 is filled (line 1), row 1 empty line 2: the offer is for row 1, kept.
    f = await _by_row(client, ws, fake_llm, m, kind, {0: "1:filled", 1: "2:empty"})
    _, value = LINE_FIELD[kind]
    assert f"lines.1.{value}" in f, kind
    assert not any(p.startswith("lines.0.") for p in f), kind


@pytest.mark.parametrize("kind", ["cost_sheet", "counter_offer"])
async def test_ac2_ac4_filled_target_row_is_never_overwritten(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master, kind: str
) -> None:
    f = await _by_row(client, ws, fake_llm, m, kind, {0: "1:empty", 1: "2:filled"})
    _, value = LINE_FIELD[kind]
    assert f"lines.1.{value}" not in f, kind
    assert not any(p.startswith("lines.0.") for p in f), kind


@pytest.mark.parametrize("kind", ["cost_sheet", "counter_offer"])
async def test_ac3_ac4_empty_first_row_is_not_written(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, m: Master, kind: str
) -> None:
    f = await _by_row(client, ws, fake_llm, m, kind, {0: "1:empty", 1: "2:empty"})
    _, value = LINE_FIELD[kind]
    assert not any(p.startswith("lines.0.") for p in f), kind
    assert f"lines.1.{value}" in f, kind
