"""Templates render in a sandbox (ADR 0052): every built-in on synthetic data, escapes blocked."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.compose_constants import AGREEMENT_TYPES, ComposeDocType
from app.services.compose.agreement import check_agreement, extract_fields
from app.services.compose.context import build_view, shared_fields
from app.services.compose.rendering import (
    MAX_SOURCE_CHARS,
    TemplateRenderError,
    builtin,
    builtin_templates,
    compile_source,
    render,
)
from app.services.compose.sample import sample_context, sample_master


@pytest.mark.parametrize("doc_type", list(ComposeDocType))
def test_every_builtin_renders_on_synthetic_data(doc_type: ComposeDocType) -> None:
    ctx = sample_context(doc_type)
    view = build_view(ctx)
    html = render(builtin(doc_type).source, view)
    assert html.startswith("<!DOCTYPE html>")
    fields = extract_fields(html)
    assert fields["doc.number"] == [ctx.doc_number]
    assert fields["doc.date"] == ["2026-12-01"]
    assert check_agreement(shared_fields(ctx, view), html) == []


# Commercial documents print parties, terms and amounts; a certificate of analysis prints the
# batch and its results instead (ADR 0135, tested below).
COMMERCIAL_AGREEMENT_TYPES = sorted(AGREEMENT_TYPES - {ComposeDocType.COA})


@pytest.mark.parametrize("doc_type", COMMERCIAL_AGREEMENT_TYPES)
def test_agreement_types_print_parties_terms_and_amounts(doc_type: ComposeDocType) -> None:
    ctx = sample_context(doc_type)
    expected = shared_fields(ctx)
    # A quotation or a supplier PO ships nothing yet: no consignee or ports (ADR 0089).
    offer = doc_type in (ComposeDocType.QUOTATION, ComposeDocType.SUPPLIER_PO)
    keys = ("seller.name", "buyer.name", "buyer.address", "incoterm", "incoterm.place")
    if not offer:
        keys = ("consignee.text", "buyer.name", "buyer.address", "incoterm", "transport.pol")
    for key in keys:
        assert key in expected
    if offer:
        assert "consignee.text" not in expected
        assert "transport.pol" not in expected
    if doc_type is not ComposeDocType.PL:
        assert expected["invoice.amount"]
        assert expected["invoice.currency"] == "USD"


def test_a_certificate_of_analysis_agrees_on_the_batch_and_every_result() -> None:
    ctx = sample_context(ComposeDocType.COA)
    expected = shared_fields(ctx)
    assert expected["seller.name"] == "Synthetic Exports & Co. Pvt Ltd"
    assert expected["analysis.product"] == "Acetone 99.5% (synthetic)"
    assert expected["analysis.batch_number"] == "B-SAMPLE-01"
    analysis = ctx.master.analysis
    assert analysis is not None
    for i, row in enumerate(analysis.rows):
        assert expected[f"analysis.rows.{i}.parameter"] == row.parameter
        assert expected[f"analysis.rows.{i}.specification"] == row.specification
    # Nothing is sold on a CoA: no consignee, terms or amounts.
    assert not {"consignee.text", "incoterm", "invoice.amount"} & set(expected)


def test_builtin_registry_covers_every_type_with_a_stable_ref() -> None:
    templates = builtin_templates()
    assert set(templates) == set(ComposeDocType)
    assert builtin(ComposeDocType.CI).ref == "builtin:CI:standard:en@1"


def test_autoescape_prints_markup_as_text() -> None:
    ctx = sample_context(ComposeDocType.CI)
    html = render(builtin(ComposeDocType.CI).source, build_view(ctx))
    assert "Rhein &lt;Synthetic&gt; Chemie GmbH" in html
    assert "<Synthetic>" not in html
    assert "Synthetic Exports &amp; Co." in html
    # ...and the agreement check reads the text back unescaped.
    assert extract_fields(html)["buyer.name"] == ["Rhein <Synthetic> Chemie GmbH"]


ESCAPES = [
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ doc.__class__ }}",
    "{{ doc.items.__globals__ }}",
    "{{ namespace.__init__.__globals__['os'] }}",
    "{{ joiner.__init__.__globals__ }}",
    "{% for k in doc.__dict__ %}{{ k }}{% endfor %}",
    "{{ lines.append(1) }}",
    "{{ doc.update({'number': 'x'}) }}",
    "{{ doc.pop('number') }}",
]


@pytest.mark.parametrize("source", ESCAPES)
def test_sandbox_escapes_are_blocked(source: str) -> None:
    view = build_view(sample_context(ComposeDocType.PI))
    with pytest.raises(TemplateRenderError) as err:
        render(source, view)
    assert err.value.kind in {"security", "undefined", "error"}


@pytest.mark.parametrize(
    "source",
    [
        "{% include '/etc/passwd' %}",
        "{% extends 'file:///etc/hosts' %}",
        "{% import '../../app/core/config.py' as c %}",
    ],
)
def test_templates_cannot_reach_the_file_system(source: str) -> None:
    with pytest.raises(TemplateRenderError):
        render(source, build_view(sample_context(ComposeDocType.PI)))


@pytest.mark.parametrize("name", ["lipsum", "cycler", "config", "request", "range_"])
def test_unsafe_or_random_globals_are_gone(name: str) -> None:
    with pytest.raises(TemplateRenderError) as err:
        render("{{ " + name + " }}", {})
    assert err.value.kind == "undefined"


def test_unknown_variables_are_errors_not_blanks() -> None:
    with pytest.raises(TemplateRenderError) as err:
        render("{{ consigne.text }}", build_view(sample_context(ComposeDocType.CI)))
    assert err.value.kind == "undefined"
    assert "consigne" in err.value.message


def test_syntax_errors_report_the_line() -> None:
    with pytest.raises(TemplateRenderError) as err:
        compile_source("<p>\n{% if %}\n</p>")
    assert err.value.kind == "syntax"
    assert err.value.line == 2


def test_oversized_sources_and_outputs_are_refused() -> None:
    with pytest.raises(TemplateRenderError) as err:
        compile_source("x" * (MAX_SOURCE_CHARS + 1))
    assert err.value.kind == "too_long"
    with pytest.raises(TemplateRenderError) as big:
        render("{% for i in range(99999) %}{{ 'x' * 50 }}{% endfor %}", {})
    assert big.value.kind == "too_large"


def test_runtime_type_errors_become_template_errors() -> None:
    with pytest.raises(TemplateRenderError) as err:
        render("{{ 1 / 0 }}", {})
    assert err.value.kind == "error"


def test_rendering_is_deterministic() -> None:
    view = build_view(sample_context(ComposeDocType.PL))
    source = builtin(ComposeDocType.PL).source
    assert render(source, view) == render(source, view)


def test_a_template_may_extend_the_base_and_use_the_macros() -> None:
    source = (
        '{% extends "_base.html" %}{% import "_macros.html" as m %}'
        "{% block heading %}MY INVOICE{% endblock %}"
        '{% block body %}{{ m.f("doc.number", doc.number) }}{% endblock %}'
    )
    html = render(source, build_view(sample_context(ComposeDocType.CI)))
    assert "MY INVOICE" in html
    assert extract_fields(html)["doc.number"] == ["CI-SAMPLE-0001"]


def test_logo_is_inlined_as_a_data_uri_only() -> None:
    ctx = sample_context(ComposeDocType.CI)
    view = build_view(ctx, logo_data_uri="data:image/png;base64,AAAA")
    html = render(builtin(ComposeDocType.CI).source, view)
    assert 'src="data:image/png;base64,AAAA"' in html


def test_sample_master_without_lc_uses_the_buyer_as_consignee() -> None:
    master = sample_master(with_lc=False)
    assert master.lc is None
    assert master.consignee_lines == master.buyer.block()


def test_quotation_presents_grouped_quantities_and_preserves_master_units() -> None:
    ctx = sample_context(ComposeDocType.QUOTATION)
    line = ctx.master.lines[0].model_copy(update={"quantity": Decimal("20000.0000"), "unit": "KGM"})
    ctx = ctx.model_copy(update={"master": ctx.master.model_copy(update={"lines": [line]})})
    html = render(builtin(ctx.doc_type).source, build_view(ctx))
    printed = extract_fields(html)
    assert printed["lines.0.quantity"] == ["20,000"]
    assert printed["lines.0.unit"] == ["kg"]
    assert ctx.master.lines[0].unit == "KGM"
    assert printed["buyer.address"][0]
    assert check_agreement(shared_fields(ctx), html) == []


def test_supplier_order_preview_has_one_landmark_and_no_skipped_headings() -> None:
    po = ComposeDocType.SUPPLIER_PO
    html = render(builtin(po).source, build_view(sample_context(po)))
    assert html.count("<main>") == html.count("</main>") == 1
    main = html.split("<main>")[1].split("</main>")[0]
    assert main.count("<h1>") == 1
    assert (
        main.index("<h1>PURCHASE ORDER</h1>")
        < main.index("<h2>Buyer</h2>")
        < main.index("<h2>Supplier</h2>")
    )
    assert "<h3>" not in main
