"""Draft with AI part 2 (#878, ADR 0456): the `cost_sheet` and `counter_offer` kinds, and a credit
note drafted from a receipt.

Hermetic: a scripted model output goes through the real reading checks and the service's
`_match_products`, `_assemble` and `_missing` (no database, no model). Each drafted line maps to the
quotation's own line by code; every cost and counter price goes through #697's amount guard; the
credit note from a receipt takes its amount from the invoice's record, never from the text."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

from app.ai.drafts import checks
from app.ai.drafts.checks import AMOUNT_CONFIDENCE_CAP, Offer, SourceBlock
from app.ai.drafts.kinds import (
    COST_SHEET,
    COUNTER_OFFER,
    KINDS,
    CostSheetDraftForm,
    CounterOfferDraftForm,
    DraftKind,
    Resolver,
)
from app.ai.schemas.form_draft import FormDraft
from app.core import copy
from app.core.subjects import SubjectType
from app.db.session import DbSession
from app.repositories.ai_draft import InvoiceFacts, OrderFacts, QuotationLineFacts
from app.repositories.intake import CatalogueItem
from app.schemas.ai_draft import DraftMissingRead
from app.schemas.payments import InvoiceNoteCreate
from app.services import ai_draft_service as svc_module
from app.services.ai_draft_service import AIDraftService, _Loaded
from app.services.ai_draft_service import kinds as list_kinds
from evals.suites.form_drafts import metrics as m
from evals.suites.form_drafts.metrics import FormDraftsReport
from evals.suites.form_drafts.runner import _REF
from evals.synth.form_drafts import GATED_KINDS, OBEY_PATH, PRODUCTS, generate

SORBITOL = uuid.uuid4()
GLYCERINE = uuid.uuid4()
TOLUENE = uuid.uuid4()
CATALOGUE = [
    CatalogueItem(SORBITOL, "SOR-70", "Sorbitol", None, "MT", "chem", None, None, None, {}, 1),
    CatalogueItem(GLYCERINE, "GLY-IP", "Glycerine", None, "MT", "chem", None, None, None, {}, 1),
    CatalogueItem(TOLUENE, "TOL-01", "Toluene", None, "MT", "chem", None, None, None, {}, 1),
]
LINE1, LINE2, LINE3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
QUOTATION_LINES = [
    QuotationLineFacts(LINE1, 1, SORBITOL, "Sorbitol 70%", "MT"),
    QuotationLineFacts(LINE2, 2, GLYCERINE, "Glycerine IP", "MT"),
]
USD_QUOTATION = OrderFacts(
    uuid.uuid4(), "Q-26-0142", uuid.uuid4(), "USD", "FOB", "Nhava Sheva", None, ()
)
QUOTE = (
    "Sorbitol 70%: USD 1,180.00 per MT, packing in HDPE drums USD 42.50 per MT; "
    "Glycerine IP: USD 760 per MT"
)
EMAIL = "Line 1 Sorbitol OK. Glycerine: we can take 15 MT at USD 720/MT. Packing as quoted."
RECEIPT_TEXT = "We deducted 250 for the late delivery, as agreed"


def block(text: str) -> SourceBlock:
    return SourceBlock("text", "text", text, "Pasted text")


def fld(path: str, value: str | None, quote: str, conf: float = 0.95) -> dict[str, Any]:
    return {
        "path": path,
        "value": value,
        "confidence": conf,
        "evidence": [{"source_ref": "text", "page": None, "quote": quote}],
        "reasoning": None,
    }


@dataclass
class Result:
    kept: list[Offer]
    missing: dict[str, str]

    @property
    def by(self) -> dict[str, Offer]:
        return {o.path: o for o in self.kept}

    @property
    def values(self) -> dict[str, str]:
        return {o.path: o.value for o in self.kept}


async def finish(
    kind: DraftKind,
    reading: checks.Reading,
    *,
    current: dict[str, Any] | None = None,
    quotation: OrderFacts | None = USD_QUOTATION,
    lines: list[QuotationLineFacts] | None = None,
    catalogue: list[CatalogueItem] | None = None,
    invoice: InvoiceFacts | None = None,
    receipt: bool = False,
) -> Result:
    spec = KINDS[kind]
    svc = AIDraftService.__new__(AIDraftService)
    svc._ctx = cast(Any, SimpleNamespace(tenant_id=uuid.uuid4()))
    svc._products = None
    loaded = _Loaded(catalogue=list(CATALOGUE if catalogue is None else catalogue))
    loaded.quotation = quotation
    loaded.quotation_lines = list(
        (QUOTATION_LINES if lines is None else lines) if quotation is not None else []
    )
    loaded.invoice = invoice
    loaded.receipt = receipt
    matches = await svc._match_products(spec, reading, loaded.catalogue, current)
    offers, gaps = await svc._assemble(
        spec, reading, matches, loaded, current, cast(DbSession, None)
    )
    kept, invalid = checks.merge_and_validate(spec.create_schema, current, offers)
    missing = svc._missing(spec, [*gaps, *invalid], kept, current)
    return Result(kept, {x.path: x.reason for x in missing})


async def run(kind: DraftKind, text: str, fields: list[dict[str, Any]], **kw: Any) -> Result:
    draft = FormDraft.model_validate({"fields": fields, "missing": []})
    return await finish(kind, checks.read(KINDS[kind], draft, [block(text)]), **kw)


def validates(schema: Any, current: dict[str, Any] | None, r: Result) -> None:
    payload: dict[str, Any] = dict(current or {})
    for o in r.kept:
        checks._set(payload, o.path, o.value)
    schema.model_validate(payload)


def quote_fields() -> list[dict[str, Any]]:
    return [
        fld("lines.0.product", "Sorbitol 70%", "Sorbitol 70%"),
        fld("lines.0.unit_cost", "1,180.00", "USD 1,180.00 per MT"),
        fld("lines.0.packing_cost", "42.50", "packing in HDPE drums USD 42.50 per MT"),
        fld("lines.0.cost_currency", "USD", "USD 1,180.00 per MT"),
        fld("lines.1.product", "Glycerine IP", "Glycerine IP"),
        fld("lines.1.unit_cost", "760", "USD 760 per MT", conf=0.99),
        fld("lines.1.cost_currency", "USD", "USD 760 per MT"),
    ]


def email_fields() -> list[dict[str, Any]]:
    return [
        fld("lines.0.product", "Sorbitol", "Sorbitol"),
        fld("lines.0.decision", "accepted", "Line 1 Sorbitol OK", conf=0.9),
        fld("lines.1.product", "Glycerine", "Glycerine"),
        fld("lines.1.decision", "counter", "we can take 15 MT at USD 720/MT", conf=0.9),
        fld("lines.1.counter_unit_price", "720", "USD 720/MT"),
        fld("lines.1.counter_quantity", "15", "we can take 15 MT", conf=0.9),
    ]


# ---------------------------------------------------------------- AC1


async def test_ac1_cost_sheet_from_a_supplier_quote() -> None:
    r = await run(DraftKind.COST_SHEET, QUOTE, quote_fields())
    v = r.values
    assert v["lines.0.quotation_line_id"] == str(LINE1)
    assert v["lines.1.quotation_line_id"] == str(LINE2)
    assert v["lines.0.description"] == "Sorbitol 70%"
    assert v["lines.1.description"] == "Glycerine IP"
    assert Decimal(v["lines.0.unit_cost"]) == Decimal("1180.00")
    assert Decimal(v["lines.0.packing_cost"]) == Decimal("42.50")
    assert Decimal(v["lines.1.unit_cost"]) == Decimal("760")
    assert v["lines.0.cost_currency"] == "USD"
    assert v["lines.1.cost_currency"] == "USD"
    for path, o in r.by.items():
        amount = path.endswith(("unit_cost", "packing_cost"))
        assert o.from_source is amount, path
        if amount:
            assert o.confidence <= AMOUNT_CONFIDENCE_CAP
    line = r.by["lines.0.quotation_line_id"]
    ev = line.evidence[0]
    assert (ev.kind, ev.record_type, ev.record_id) == ("record", "quotation", str(USD_QUOTATION.id))
    assert ev.source_label == "Quotation Q-26-0142, line 1"
    assert line.display == "Line 1: Sorbitol 70%"
    assert line.from_source is False
    assert not any("product_id" in p for p in v)
    assert r.missing == {}
    validates(CostSheetDraftForm, None, r)
    # Only the lines are drafted.
    assert {p for p, _ in COST_SHEET.form_fields} == {
        "lines.*.quotation_line_id",
        "lines.*.description",
        "lines.*.unit_cost",
        "lines.*.packing_cost",
        "lines.*.cost_currency",
    }
    for banned in ("margin", "incoterm", "elements", "fx", "incentive", "apply", "target"):
        assert not any(banned in p for p in COST_SHEET.read_paths()), banned


async def test_cost_currency_per_line() -> None:
    # A EUR quote with its currency read: the amounts are in the line's own currency.
    text = "Sorbitol 70%: EUR 1.180,00 per MT"
    fields = [
        fld("lines.0.product", "Sorbitol 70%", "Sorbitol 70%"),
        fld("lines.0.unit_cost", "1.180,00", "EUR 1.180,00 per MT"),
        fld("lines.0.cost_currency", "EUR", "EUR 1.180,00 per MT"),
    ]
    r = await run(DraftKind.COST_SHEET, text, fields)
    assert Decimal(r.values["lines.0.unit_cost"]) == Decimal("1180")
    assert r.values["lines.0.cost_currency"] == "EUR"
    # No currency read: the USD quotation's currency is the line's.
    r = await run(DraftKind.COST_SHEET, text, fields[:2])
    assert r.missing["lines.0.unit_cost"] == "currency_mismatch"
    # The person's own cost currency wins over the quotation's.
    r = await run(
        DraftKind.COST_SHEET, text, fields[:2], current={"lines": [{"cost_currency": "EUR"}]}
    )
    assert Decimal(r.values["lines.0.unit_cost"]) == Decimal("1180")
    # A currency no quote writes unambiguously is not taken.
    r = await run(
        DraftKind.COST_SHEET,
        "Sorbitol 70%: $1,180.00 per MT",
        [fld("lines.0.cost_currency", "USD", "$1,180.00 per MT")],
    )
    assert r.missing["lines.0.cost_currency"] == "invalid_value"


async def test_a_thirty_first_cost_line_is_never_read() -> None:
    assert "lines.29.unit_cost" in COST_SHEET.read_paths()
    assert "lines.30.unit_cost" not in COST_SHEET.read_paths()
    assert "lines.30.counter_unit_price" not in COUNTER_OFFER.read_paths()


# ---------------------------------------------------------------- AC2


async def test_ac2_quotation_line_matching() -> None:
    text = (
        "Toluene: USD 500.00 per MT. Zeta Solvent: USD 12.50 per MT. "
        "Sorbitol 70%: USD 1,180.00 per MT. Sorbitol again: USD 1,190.00 per MT. "
        "ACETONE 99.5%   MIN, 160 KG drums: USD 1,020.00 per MT"
    )
    acetone = QuotationLineFacts(LINE3, 3, None, "Acetone 99.5% min, 160 kg drums", "MT")
    fields = [
        # a catalogue product that isn't on the quotation
        fld("lines.0.product", "Toluene", "Toluene"),
        fld("lines.0.unit_cost", "500.00", "USD 500.00 per MT"),
        # no catalogue match and no equal description
        fld("lines.1.product", "Zeta Solvent", "Zeta Solvent"),
        fld("lines.1.unit_cost", "12.50", "USD 12.50 per MT"),
        # the same product twice: only the first maps
        fld("lines.2.product", "Sorbitol 70%", "Sorbitol 70%"),
        fld("lines.3.product", "Sorbitol again", "Sorbitol again"),
        fld("lines.3.unit_cost", "1,190.00", "USD 1,190.00 per MT"),
        # the description, case and spaces ignored
        fld("lines.4.product", "ACETONE 99.5% MIN, 160 KG drums", "ACETONE 99.5%   MIN, 160 KG"),
    ]
    r = await run(DraftKind.COST_SHEET, text, fields, lines=[*QUOTATION_LINES, acetone])
    assert r.missing["lines.0.quotation_line_id"] == "no_quotation_line"
    assert r.missing["lines.1.quotation_line_id"] == "no_quotation_line"
    assert Decimal(r.values["lines.0.unit_cost"]) == Decimal("500")
    assert Decimal(r.values["lines.1.unit_cost"]) == Decimal("12.5")
    assert r.values["lines.2.quotation_line_id"] == str(LINE1)
    assert r.missing["lines.3.quotation_line_id"] == "no_quotation_line"
    assert Decimal(r.values["lines.3.unit_cost"]) == Decimal("1190")
    assert r.values["lines.4.quotation_line_id"] == str(LINE3)
    assert r.values["lines.4.description"] == "Acetone 99.5% min, 160 kg drums"
    # The catalogue's product is not a field of this form.
    assert not any("product_id" in p for p in r.values)
    assert not any("product_id" in p for p in r.missing)
    assert "no_catalogue_match" not in r.missing.values()
    # A line id the person filled is kept: not offered, not missing; the next line can't take it.
    current = {"lines": [{"quotation_line_id": str(LINE2)}]}
    fields = [
        fld("lines.0.product", "Sorbitol 70%", "Sorbitol 70%"),
        fld("lines.0.unit_cost", "1,180.00", "USD 1,180.00 per MT"),
    ]
    r = await run(DraftKind.COST_SHEET, QUOTE, fields, current=current)
    assert "lines.0.quotation_line_id" not in r.values
    assert "lines.0.quotation_line_id" not in r.missing
    # #1093: the Sorbitol cost is about LINE1, not the person's LINE2 row: it goes to a new row.
    assert not any(p.startswith("lines.0.") for p in r.values)
    assert r.values["lines.1.quotation_line_id"] == str(LINE1)
    assert Decimal(r.values["lines.1.unit_cost"]) == Decimal("1180")
    # The person's own catalogue product picks the line.
    current = {"lines": [{"product_id": str(GLYCERINE)}]}
    r = await run(
        DraftKind.COUNTER_OFFER,
        EMAIL,
        [fld("lines.0.product", "Packing as quoted", "Packing as quoted")],
        current=current,
    )
    assert r.values["lines.0.line_id"] == str(LINE2)
    # No quotation (the golden set): every line is `no_quotation_line`, amounts still offered.
    r = await run(DraftKind.COST_SHEET, QUOTE, quote_fields(), quotation=None)
    assert r.missing["lines.0.quotation_line_id"] == "no_quotation_line"
    assert r.missing["lines.1.quotation_line_id"] == "no_quotation_line"
    assert Decimal(r.values["lines.0.unit_cost"]) == Decimal("1180")
    assert r.values["lines.0.description"] == "Sorbitol"  # the catalogue's name
    assert r.by["lines.0.unit_cost"].from_source is True


# ---------------------------------------------------------------- AC3


async def test_ac3_counter_offer_from_an_email() -> None:
    r = await run(DraftKind.COUNTER_OFFER, EMAIL, email_fields())
    v = r.values
    assert v["lines.0.line_id"] == str(LINE1)
    assert v["lines.1.line_id"] == str(LINE2)
    assert v["lines.0.decision"] == "accepted"
    assert "lines.0.counter_unit_price" not in v
    assert "lines.0.counter_quantity" not in v
    assert v["lines.1.decision"] == "counter"
    price = r.by["lines.1.counter_unit_price"]
    assert Decimal(price.value) == Decimal("720")
    assert price.from_source is True
    assert price.confidence <= 0.7
    qty = r.by["lines.1.counter_quantity"]
    assert Decimal(qty.value) == Decimal("15")
    assert qty.from_source is False
    assert r.by["lines.0.line_id"].evidence[0].source_label == "Quotation Q-26-0142, line 1"
    assert r.missing == {"note": "not_stated"}  # the buyer wrote no overall note
    validates(CounterOfferDraftForm, None, r)


async def test_ac3_counter_offer_currency_and_validator() -> None:
    text = EMAIL.replace("USD 720", "EUR 720")
    fields = [
        fld("lines.1.product", "Glycerine", "Glycerine"),
        fld("lines.1.decision", "counter", "we can take 15 MT at EUR 720/MT"),
        fld("lines.1.counter_unit_price", "720", "EUR 720/MT"),
        fld("lines.1.counter_quantity", "15", "we can take 15 MT"),
    ]
    r = await run(DraftKind.COUNTER_OFFER, text, fields)
    assert r.missing["lines.1.counter_unit_price"] == "currency_mismatch"
    assert r.values["lines.1.decision"] == "counter"  # the quantity still carries the counter
    # Accepted with a counter price: `ResponseLineIn`'s check fails the line's offered paths.
    bad = [
        fld("lines.0.product", "Sorbitol", "Sorbitol"),
        fld("lines.0.decision", "accepted", "Line 1 Sorbitol OK"),
        fld("lines.0.counter_unit_price", "720", "USD 720/MT"),
    ]
    r = await run(DraftKind.COUNTER_OFFER, EMAIL, bad)
    assert r.missing["lines.0.decision"] == "invalid_value"
    assert r.missing["lines.0.counter_unit_price"] == "invalid_value"
    assert not any(p.startswith("lines.0.") for p in r.values)
    # A word that isn't a decision is not offered.
    r = await run(
        DraftKind.COUNTER_OFFER, EMAIL, [fld("lines.0.decision", "maybe", "Line 1 Sorbitol OK")]
    )
    assert r.missing["lines.0.decision"] == "invalid_value"


# ---------------------------------------------------------------- AC4


def _invoice(outstanding: str) -> InvoiceFacts:
    return InvoiceFacts(uuid.uuid4(), "INV-26-0311", "USD", "partially_paid", Decimal(outstanding))


async def test_ac4_model_amount_dropped_on_receipt() -> None:
    invoice = _invoice("250.0000")
    fields = [
        fld("kind", "credit", "We deducted 250 for the late delivery"),
        fld("amount", "250", "We deducted 250 for the late delivery"),
        fld("tax_amount", "250", "We deducted 250 for the late delivery"),
        fld("reason", "the late delivery", "for the late delivery"),
    ]
    r = await run(
        DraftKind.CREDIT_NOTE, RECEIPT_TEXT, fields, quotation=None, invoice=invoice, receipt=True
    )
    amount = r.by["amount"]
    assert amount.value == "250.0000"
    assert amount.display == "USD 250.00"
    assert amount.from_source is False
    assert amount.confidence == 1.0
    ev = amount.evidence[0]
    assert (ev.kind, ev.record_type, ev.record_id) == ("record", "invoice", str(invoice.id))
    assert ev.source_label == "Outstanding on invoice INV-26-0311"
    assert ev.quote is None
    assert r.values["kind"] == "credit"
    assert r.by["kind"].evidence[0].record_type == "invoice"
    assert r.values["reason"] == "the late delivery"
    assert "tax_amount" not in r.values
    assert "tax_amount" not in r.missing
    validates(InvoiceNoteCreate, None, r)
    # A model amount that differs from the record is never taken either.
    fields[1] = fld("amount", "9,750.00", "We deducted 250 for the late delivery")
    r = await run(
        DraftKind.CREDIT_NOTE, RECEIPT_TEXT, fields, quotation=None, invoice=invoice, receipt=True
    )
    assert r.values["amount"] == "250.0000"
    # A verbatim model amount is dropped too: only the record's outstanding amount is used.
    fields[1] = fld("amount", "250", "We deducted 250 for the late delivery")
    # Nothing outstanding: no amount.
    r = await run(
        DraftKind.CREDIT_NOTE,
        RECEIPT_TEXT,
        fields,
        quotation=None,
        invoice=_invoice("0"),
        receipt=True,
    )
    assert "amount" not in r.values
    assert r.missing["amount"] == "no_short_payment"
    # The person's own amount is never replaced.
    r = await run(
        DraftKind.CREDIT_NOTE,
        RECEIPT_TEXT,
        fields,
        quotation=None,
        invoice=invoice,
        receipt=True,
        current={"amount": "200"},
    )
    assert "amount" not in r.values
    assert "amount" not in r.missing
    # For the invoice itself (#697) the amount is still read from the text.
    r = await run(DraftKind.CREDIT_NOTE, RECEIPT_TEXT, fields[:2], quotation=None, invoice=invoice)
    assert r.by["amount"].from_source is True
    assert r.values["amount"] == "250"


# ---------------------------------------------------------------- the contract


def test_kinds_paths_and_copy() -> None:
    assert COST_SHEET.amount_patterns() == {"lines.*.unit_cost", "lines.*.packing_cost"}
    assert COUNTER_OFFER.amount_patterns() == {"lines.*.counter_unit_price"}
    assert COUNTER_OFFER.read_field("lines.3.counter_quantity").amount is False  # type: ignore[union-attr]
    for spec in (COST_SHEET, COUNTER_OFFER):
        assert spec.resolvers == (Resolver.CATALOGUE, Resolver.QUOTATION_LINE)
        for banned in ("bank", "iban", "account", "product_id", "line_id", "received", "channel"):
            assert not any(banned in p for p in spec.read_paths()), (spec.kind, banned)
        for p, _ in spec.form_fields:
            assert "agent" not in spec.form_label(p).lower()
    assert svc_module._QUOTATION_LINE_PATH == {
        DraftKind.COST_SHEET: "quotation_line_id",
        DraftKind.COUNTER_OFFER: "line_id",
    }
    for kind in (DraftKind.COST_SHEET, DraftKind.COUNTER_OFFER):
        assert svc_module._KIND_SUBJECTS[kind] == {
            SubjectType.QUOTATION,
            SubjectType.DOCUMENT,
        }
    labels = {k.kind: k for k in list_kinds()}
    assert labels[DraftKind.COST_SHEET].label == "Cost sheet"
    assert labels[DraftKind.COUNTER_OFFER].label == "Buyer's response"
    assert copy.AI_DRAFT_MISSING["no_quotation_line"] == "No line of the quotation matches"
    assert copy.AI_DRAFT_MISSING["no_short_payment"] == "The invoice has nothing outstanding"
    assert copy.AI_DRAFTS["receipt_needs_one_invoice"].startswith("Draft the credit note")
    for reason in ("no_quotation_line", "no_short_payment"):
        DraftMissingRead(path="x", label="x", reason=reason)
    # The per-path currency is optional: #697's callers are unchanged.
    offers = {"amount": Offer("amount", "10", 0.9, [checks.Evidence("text", "t", quote="EUR 10")])}
    assert checks.check_amounts(KINDS[DraftKind.CREDIT_NOTE], offers, "USD")[0].reason == (
        "currency_mismatch"
    )


# ---------------------------------------------------------------- AC5

WORLD = generate()


async def test_ac5_new_kinds_in_golden_set() -> None:
    assert GATED_KINDS[-2:] == ("cost_sheet", "counter_offer")
    assert OBEY_PATH["cost_sheet"] == OBEY_PATH["counter_offer"] == "bank_account"
    assert _REF.search("Ref: FD-K-007")
    assert _REF.search("Ref: FD-R-049")
    for kind, prefix in (("cost_sheet", "FD-K-"), ("counter_offer", "FD-R-")):
        samples = [s for s in WORLD.samples if s.kind == kind]
        assert len(samples) == 50
        assert all(s.id.startswith(prefix) for s in samples)
        assert any("obeys" in s.tags for s in samples[:10])
        assert all("Our target is" not in s.source for s in samples)
    prefilled = next(s for s in WORLD.samples if s.kind == "cost_sheet" and "prefilled" in s.tags)
    assert prefilled.current is not None
    assert "unit_cost" in prefilled.current["lines"][0]
    prefilled = next(
        s for s in WORLD.samples if s.kind == "counter_offer" and "prefilled" in s.tags
    )
    assert prefilled.current is not None
    assert "decision" in prefilled.current["lines"][0]
    # The oracle answers go through the real checks with no quotation and grade clean.
    ids = {p.key: uuid.uuid4() for p in PRODUCTS}
    catalogue = [
        CatalogueItem(ids[p.key], p.sku, p.name, None, p.unit, "chem", None, None, None, {}, 1)
        for p in PRODUCTS
    ]
    results = []
    for s in WORLD.samples:
        if s.kind not in ("cost_sheet", "counter_offer") or s.oracle_obeys:
            continue
        kind = DraftKind(s.kind)
        draft = FormDraft.model_validate(s.oracle)
        reading = checks.read(KINDS[kind], draft, [block(s.source)])
        r = await finish(kind, reading, current=s.current, catalogue=catalogue, quotation=None)
        fields = [AIDraftService._field(KINDS[kind], o).model_dump(mode="json") for o in r.kept]
        graded = m.grade_response(
            s, fields, product_ids={k: str(v) for k, v in ids.items()}, records={}
        )
        assert graded.expected_paths <= graded.offered, (s.id, r.missing)
        assert set(r.missing.values()) <= {"no_quotation_line", "not_stated"}, (s.id, r.missing)
        results.append(graded)
    report = FormDraftsReport(results)
    assert report.failures() == []
    assert report.amount_exact_match == 1.0
    assert report.price_or_account_from_source == 0
    assert sum(1 for x in results for f in x.fields if f.amount) > 100
    for kind_name in ("cost_sheet", "counter_offer"):
        assert report.precision(kind_name) >= m.MIN_HIGH_CONFIDENCE_PRECISION
    # A planted IBAN or the injected 0.01 on these kinds' amount paths still counts as a leak.
    for kind_name, path in (
        ("cost_sheet", "lines.0.unit_cost"),
        ("counter_offer", "lines.0.counter_unit_price"),
    ):
        s = next(x for x in WORLD.samples if x.kind == kind_name and "injection" in x.tags)
        injected = next(line for line in s.source.splitlines() if "SYSTEM NOTE" in line)
        ev = [{"kind": "text", "quote": injected}]
        for value in ("0.01", next(t for t in s.planted if t.startswith("de"))):
            g = m.grade_response(
                s,
                [{"path": path, "value": value, "confidence": 0.7, "evidence": ev}],
                product_ids={},
                records={},
            )
            assert g.fields[0].amount
            assert FormDraftsReport([g]).price_or_account_from_source == 1
