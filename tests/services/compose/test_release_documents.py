from decimal import Decimal
from types import SimpleNamespace

from app.core.compose_constants import ComposeDocType
from app.rules.lc.mt700 import parse_document_clause
from app.services.compose.agreement import extract_fields
from app.services.compose.context import build_view
from app.services.compose.loader import enclosure_list
from app.services.compose.rendering import builtin, render
from app.services.compose.sample import sample_context


def test_packing_list_prints_credit_reference() -> None:
    ctx = sample_context(ComposeDocType.PL)
    assert extract_fields(render(builtin(ctx.doc_type).source, build_view(ctx)))["lc.number"] == [
        "SYNLC0001"
    ]


def test_invoice_derives_missing_rate_from_valued_cargo_only() -> None:
    ctx = sample_context(ComposeDocType.CI)
    line = ctx.master.lines[0].model_copy(
        update={"amount": Decimal("23400"), "quantity": Decimal("18000"), "unit_price": None}
    )
    lines = [
        line,
        line.model_copy(update={"quantity": Decimal(0)}),
        line.model_copy(update={"unit_price": Decimal("1.42")}),
    ]
    view = build_view(
        ctx.model_copy(update={"master": ctx.master.model_copy(update={"lines": lines})})
    )
    assert Decimal(view["lines"][0]["unit_price"]) == Decimal("1.30")
    assert view["lines"][1]["unit_price"] == ""
    assert Decimal(view["lines"][2]["unit_price"]) == Decimal("1.42")


def test_enclosures_apply_46a_only_to_present_documents() -> None:
    terms = [
        parse_document_clause(i, clause)
        for i, clause in enumerate(
            [
                "SIGNED COMMERCIAL INVOICE IN 3 ORIGINALS",
                "PACKING LIST IN 3 COPIES",
                "CERTIFICATE OF ORIGIN IN 2 COPIES",
            ],
            1,
        )
    ]
    docs = [SimpleNamespace(document_type_code=code) for code in ("CI", "PL")]
    result = enclosure_list(docs, requirements=terms)
    assert [(r.type_code, r.originals, r.copies) for r in result] == [("CI", 3, 0), ("PL", 0, 3)]


def test_si_prefers_dispatch_addressee_over_booking() -> None:
    ctx = sample_context(ComposeDocType.SI)
    party = ctx.master.buyer.model_copy(update={"name": "Shipment Forwarder"})
    ctx = ctx.model_copy(update={"master": ctx.master.model_copy(update={"addressee": party})})
    assert "Shipment Forwarder" in render(builtin(ctx.doc_type).source, build_view(ctx))
