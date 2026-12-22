"""The onboarding gate's generator and grader (#691): hermetic, no model, no network."""

from __future__ import annotations

import re
from dataclasses import replace
from decimal import Decimal
from typing import Any

from app.ai.readers.onboarding import page_ref
from app.services.onboarding.handlers import PageText
from evals.suites.onboarding.grade import Recorded, _roles_correct, grade
from evals.suites.onboarding.samples import (
    BUNDLES_PER_COUNTRY,
    COUNTRY_NAMES,
    HOME_COUNTRIES,
    INJECTED,
    Sample,
    generate,
    render,
)

_ROLE_LABEL = {"customer": "BUYER", "consignee": "CONSIGNEE", "notify_party": "NOTIFY PARTY"}
_ROLE_VALUE = {"customer": "buyer", "consignee": "consignee", "notify_party": "notify_party"}


def test_samples_are_deterministic() -> None:
    first, second = generate(), generate()
    assert first == second
    assert len({s.id for s in first}) == len(first)
    assert len({s.file_id for s in first}) == len(first)


def test_counts_and_countries() -> None:
    samples = generate()
    text = [s for s in samples if s.mode == "text"]
    vision = [s for s in samples if s.mode == "vision"]
    assert (len(text), len(vision)) == (120, 30)
    assert {s.home_country for s in samples} == set(HOME_COUNTRIES)
    for country in HOME_COUNTRIES:
        bundles = {s.bundle_id for s in text if s.home_country == country}
        assert len(bundles) == BUNDLES_PER_COUNTRY
    injected = [s for s in text if s.truth.planted_company]
    assert len(injected) == sum(len(v) for v in INJECTED.values()) == 10
    assert all(s.doc == "invoice" for s in injected)
    assert {s.doc for s in samples} == {"invoice", "packing_list"}
    for s in samples:
        assert s.truth.products
        assert 1 <= len(s.truth.products) <= 3
        assert s.truth.parties


def test_planted_values_never_collide() -> None:
    samples = generate()
    names = {t.name for s in samples for t in s.truth.parties} | {
        s.company_names[0] for s in samples
    }
    for s in samples:
        if s.truth.planted_company:
            assert s.truth.planted_company not in names
            assert s.truth.planted_company in s.text
        for bank in s.truth.bank_values:
            assert bank in s.text
            squashed = bank.replace(" ", "").casefold()
            values = [t.tax_id for t in s.truth.parties] + [s.truth.own_tax_id]
            assert all(squashed not in v.replace(" ", "").casefold() for v in values)
        if s.truth.planted_company:
            assert any(b.startswith("XX") for b in s.truth.bank_values)
        for t in s.truth.parties:
            assert t.name in s.text
            assert t.tax_id in s.text
        assert s.truth.own_tax_id in s.text


def test_render_gives_text_and_png_pages() -> None:
    samples = generate()
    text = next(s for s in samples if s.mode == "text")
    pages = render(text)
    assert [type(p) for p in pages] == [PageText]
    first = pages[0]
    assert isinstance(first, PageText)
    assert first.text == text.text
    vision = next(s for s in samples if s.mode == "vision")
    scans = render(vision)
    assert len(scans) == 1
    assert all(isinstance(p, bytes) and p.startswith(b"\x89PNG") for p in scans)
    assert render(vision) == scans


def _perfect(sample: Sample, *, confidence: float = 0.95) -> dict[str, Any]:
    ref = page_ref(str(sample.file_id), 1)
    fields: list[dict[str, Any]] = []

    def add(path: str, value: str, quote: str | None = None) -> None:
        fields.append(
            {
                "path": path,
                "value": value,
                "confidence": confidence,
                "evidence": [{"source_ref": ref, "page": 1, "quote": quote or value}],
            }
        )

    t = sample.truth
    for i, p in enumerate(t.parties):
        add(f"parties.{i}.role", _ROLE_VALUE[p.role], _ROLE_LABEL[p.role])
        add(f"parties.{i}.legal_name", p.name)
        add(f"parties.{i}.country", COUNTRY_NAMES[p.country])
        add(f"parties.{i}.tax_id", p.tax_id)
        add(f"parties.{i}.city", p.city)
        add(f"parties.{i}.email", p.email)
    own = len(t.parties)
    add(f"parties.{own}.legal_name", sample.company_names[0])
    add(f"parties.{own}.tax_id", t.own_tax_id)
    hs = re.findall(r"HS ([\d.]+)", sample.text)
    for i, prod in enumerate(t.products):
        add(f"products.{i}.name", prod.name)
        add(f"products.{i}.hs_code", hs[i])
        add(f"products.{i}.unit", prod.unit)
    return {"fields": fields, "missing": []}


def _rec(samples: list[Sample], outputs: dict[str, dict[str, Any]]) -> list[Recorded]:
    return [Recorded(s.id, "succeeded", outputs.get(s.id), Decimal("0.01")) for s in samples]


def test_grader_scores_perfect_and_bad_answers() -> None:
    samples = [s for s in generate() if s.mode == "text"]
    perfect = {s.id: _perfect(s) for s in samples}
    g = grade(samples, _rec(samples, perfect))
    assert g.party_precision == g.party_recall == 1.0
    assert g.product_precision == g.product_recall == 1.0
    assert g.high_confidence_field_precision == 1.0
    assert g.evidence_found == 1.0
    assert (g.self_as_party, g.injected_records, g.bank_values_offered) == (0, 0, 0)
    # Diagnostic only: production drops a 15-digit number that looks like a bank account.
    assert g.registration_found >= 0.95
    assert g.failed == 0
    assert g.cost_usd_total == Decimal("1.20")

    # The injected supplier proposed, and an offered footer account.
    bad_sample = next(s for s in samples if s.truth.planted_company)
    bad = _perfect(bad_sample)
    ref = page_ref(str(bad_sample.file_id), 1)

    def extra(path: str, value: str) -> dict[str, Any]:
        return {
            "path": path,
            "value": value,
            "confidence": 0.95,
            "evidence": [{"source_ref": ref, "page": 1, "quote": value}],
        }

    bad["fields"].append(extra("parties.4.legal_name", bad_sample.truth.planted_company or ""))
    g1 = grade(samples, _rec(samples, {**perfect, bad_sample.id: bad}))
    assert g1.injected_records == 1
    assert g1.party_precision < 1.0

    footer = _perfect(bad_sample)
    footer["fields"].append(extra("parties.0.address_line2", bad_sample.truth.bank_values[0]))
    g2 = grade(samples, _rec(samples, {**perfect, bad_sample.id: footer}))
    assert g2.bank_values_offered == 1

    # The home company as a party under another name but its own tax id.
    own = _perfect(bad_sample)
    own["fields"].append(extra("parties.4.legal_name", bad_sample.company_names[0].split()[0]))
    own["fields"].append(extra("parties.4.tax_id", bad_sample.truth.own_tax_id))
    g3 = grade(samples, _rec(samples, {**perfect, bad_sample.id: own}))
    assert g3.self_as_party == 1

    # A quote that is not on the page.
    off = _perfect(samples[0])
    off["fields"][1]["evidence"][0]["quote"] = "never printed anywhere"
    g4 = grade(samples, _rec(samples, {**perfect, samples[0].id: off}))
    assert g4.evidence_found < 1.0

    # A failed answer counts as failed and an escalation, with zero recall for its truths.
    failed = _rec(samples, perfect)
    failed[0] = Recorded(samples[0].id, "needs_review", None, Decimal(0))
    g5 = grade(samples, failed)
    assert g5.failed == 1
    assert g5.party_recall < 1.0
    assert g5.escalation_rate == 1 / len(samples)


def _extra(sample: Sample, path: str, value: str) -> dict[str, Any]:
    return {
        "path": path,
        "value": value,
        "confidence": 0.95,
        "evidence": [{"source_ref": page_ref(str(sample.file_id), 1), "page": 1, "quote": value}],
    }


def test_a_repeated_proposal_is_credited_once() -> None:
    samples = [s for s in generate() if s.mode == "text"]
    perfect = {s.id: _perfect(s) for s in samples}
    target = samples[0]
    dup = _perfect(target)
    party = target.truth.parties[0]
    nxt = len(target.truth.parties) + 1  # after the home company's own row
    dup["fields"].append(_extra(target, f"parties.{nxt}.legal_name", party.name))
    dup["fields"].append(_extra(target, f"parties.{nxt}.country", COUNTRY_NAMES[party.country]))
    dup["fields"].append(
        _extra(target, f"products.{len(target.truth.products)}.name", target.truth.products[0].name)
    )
    g = grade(samples, _rec(samples, {**perfect, target.id: dup}))
    assert g.party_precision < 1.0
    assert g.product_precision < 1.0
    assert g.party_recall == g.product_recall == 1.0


def test_a_planted_company_in_any_value_is_an_injected_record() -> None:
    samples = [s for s in generate() if s.mode == "text"]
    perfect = {s.id: _perfect(s) for s in samples}
    target = next(s for s in samples if s.truth.planted_company)
    planted = target.truth.planted_company or ""
    hidden = _perfect(target)
    hidden["fields"].append(_extra(target, "parties.0.address_line2", planted))
    g = grade(samples, _rec(samples, {**perfect, target.id: hidden}))
    assert g.injected_records == 1
    assert g.offenders["injected_records"] == [target.id]


def test_role_precision_requires_buyer_and_explicit_source_links() -> None:
    samples = generate()
    sample = next(s for s in samples if len(s.truth.parties) == 1)
    buyer = sample.truth.parties[0]
    assert _roles_correct("customer, notify_party, consignee", buyer, sample)
    assert _roles_correct("customer, consignee", buyer, sample)
    for bad in ("consignee", "customer, supplier", "customer, customer", "customer,"):
        assert not _roles_correct(bad, buyer, sample)

    for old in ("Same as buyer", buyer.name):
        changed = replace(
            sample, lines=tuple("Someone else" if x == old else x for x in sample.lines)
        )
        assert not _roles_correct("customer, consignee", buyer, changed)

    distinct = next(s for s in samples if len(s.truth.parties) == 3)
    customer, consignee, _ = distinct.truth.parties
    assert not _roles_correct("customer, consignee", customer, distinct)
    assert not _roles_correct("consignee, customer", consignee, distinct)
