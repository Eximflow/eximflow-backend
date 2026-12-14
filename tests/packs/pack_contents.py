"""The pack contents check for pack framework v2 facts (ADR 0230).

`problems(pack)` lists every rule a pack's facts break, as readable lines. It is data-driven: a
new pack, or new facts in an existing one, is checked without touching this file. The rules a
single fact enforces on construction (`app/packs/facts.py`) are checked again here, so this file
is the one list of what a pack must satisfy.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import date

from app.packs.base import CountryPack
from app.packs.facts import (
    CODE,
    KNOWN_CELLS,
    RECORDS,
    AdvanceFiling,
    CustomsValueRule,
    DocumentLanguageRule,
    EInvoiceScheme,
    FactStatus,
    NumberingRule,
    PackCalendar,
    PackFact,
    ResidencyRule,
    RetentionRule,
    StartEvent,
    TaxTreatment,
    TreatmentKind,
)
from app.packs.registry import EU_MEMBER_STATES
from app.validators.iso import validate_currency

# Document type codes seeded by migrations 0013, 0024, 0051, 0054, 0585 and 0913; the integration
# test `test_pack_document_types_exist` checks the database holds every code a pack names.
KNOWN_DOCUMENT_TYPES = frozenset(
    {
        "PO", "PI", "CI", "PL", "BKG", "SI", "VGM", "BL_DRAFT", "BL", "SWB", "AWB", "CMR",
        "ARRIVAL_NOTICE", "DO", "FREIGHT_INV", "COO", "COO_PREF", "HEALTH", "PHYTO", "FUMIG",
        "NWPD", "NONRAD", "DGD", "MSDS", "COA", "INSP", "INS", "LC", "LC_AMD", "DRAFT", "BC",
        "PAYMENT_ADVICE", "ECTN", "CUSTOMS_DEC", "LC_COVER", "QUOTATION", "SUPPLIER_PO",
        "CUSTOMS_CHECKLIST",
        "EXIT_CONFIRMATION",
        "JOB_WORK_CHALLAN",
    }
)  # fmt: skip
AGENT_WORD = re.compile(r"\bagents?\b", re.IGNORECASE)
EARLIEST, LATEST = date.min, date.max


def document_types(pack: CountryPack) -> Iterator[str]:
    """Every document type code the pack's facts name."""
    for t in pack.tax_treatments:
        if t.evidence is not None:
            yield from t.evidence.codes
    for r in pack.retention:
        yield from r.document_types
    for d in pack.document_languages:
        if d.document != RECORDS:
            yield d.document
    for n in pack.numbering:
        yield n.document
    yield from pack.job_work_documents()


def texts(pack: CountryPack) -> Iterator[str]:
    """User-facing text of the pack's facts (names, legends, rules, notes)."""
    for fact in pack.facts():
        if fact.provenance.verify:
            yield fact.provenance.verify
    for t in pack.tax_treatments:
        yield from (t.name, t.applies_when, t.legal_basis, *t.notes)
        if t.legend:
            yield t.legend
        if t.evidence is not None:
            if t.evidence.consequence:
                yield t.evidence.consequence
            if t.evidence.deadline is not None:
                yield t.evidence.deadline.rule
    for s in pack.e_invoice:
        yield from (s.name, s.issued_through, *s.notes, *(p.scope for p in s.phases))
        if s.issue_deadline is not None:
            yield s.issue_deadline.rule
    for r in pack.retention:
        yield from (r.name, r.legal_basis, *r.notes)
    for v in pack.customs_value:
        yield from (v.description, v.legal_basis, *v.notes, *(lv.name for lv in v.levies))
    for f in pack.advance_filings:
        yield from (f.name, *f.notes, *(d.rule for d in f.deadlines))
        yield from (d.condition for d in f.deadlines if d.condition)
        if f.applies_to:
            yield f.applies_to
    for c in pack.calendar:
        yield from c.notes
    if pack.residency is not None:
        for rr in pack.residency.rules:
            yield from (rr.summary, rr.legal_basis)
            yield from (x for x in (rr.authorisation, rr.tenant_duty) if x)
    for d in pack.document_languages:
        yield d.rule
    for n in pack.numbering:
        yield n.rule


def _key(fact: PackFact) -> tuple[str, str | None, str | None]:
    """What makes a fact unique within a pack, apart from its validity window."""
    match fact:
        case TaxTreatment():
            return ("tax_treatment", fact.code, fact.member_state)
        case EInvoiceScheme():
            return ("e_invoice", fact.code, fact.member_state)
        case RetentionRule():
            return ("retention", fact.code, fact.member_state)
        case CustomsValueRule():
            return ("customs_value", None, fact.member_state)
        case AdvanceFiling():
            return ("advance_filing", fact.code, fact.member_state)
        case PackCalendar():
            return ("calendar", None, fact.member_state)
        case ResidencyRule():
            return ("residency", fact.code, fact.member_state)
        case DocumentLanguageRule():
            return ("document_language", fact.document, fact.member_state)
        case NumberingRule():
            return ("numbering", fact.document, fact.member_state)
        case _:  # nested facts (evidence, levies) are unique through their parent
            return ("nested", str(id(fact)), None)


def overlapping(a: PackFact, b: PackFact) -> bool:
    a_from, a_to = a.effective_from or EARLIEST, a.effective_to or LATEST
    b_from, b_to = b.effective_from or EARLIEST, b.effective_to or LATEST
    return a_from <= b_to and b_from <= a_to


def problems(pack: CountryPack) -> list[str]:
    out: list[str] = []
    where = pack.code + (f"/{pack.member_state}" if pack.member_state else "")

    # Every fact has a source and a status.
    for fact in pack.facts():
        p = fact.provenance
        label = f"{where} {type(fact).__name__} {_key(fact)[1] or ''}".rstrip()
        if not p.sources or not all(s.strip() for s in p.sources):
            out.append(f"{label}: no source")
        if p.status not in FactStatus:
            out.append(f"{label}: unknown status {p.status!r}")
        if p.status is FactStatus.VERIFIED and not any(s.startswith("https://") for s in p.sources):
            out.append(f"{label}: verified without a primary-source URL")
        if p.status is FactStatus.TO_VERIFY and not (p.verify and p.verify.strip()):
            out.append(f"{label}: to verify without saying what")
        if fact.effective_from and fact.effective_to and fact.effective_to < fact.effective_from:
            out.append(f"{label}: window ends before it starts")
        if fact.member_state is not None and (
            pack.code != "EU" or fact.member_state not in EU_MEMBER_STATES | {"XI"}
        ):
            out.append(f"{label}: member_state {fact.member_state} outside the EU pack")

    # Codes are unique within a pack; rows sharing a key have windows that don't overlap.
    groups: defaultdict[tuple[str, str | None, str | None], list[PackFact]] = defaultdict(list)
    for fact in pack.facts():
        groups[_key(fact)].append(fact)
    for key, facts in groups.items():
        for i, a in enumerate(facts):
            for b in facts[i + 1 :]:
                if overlapping(a, b):
                    out.append(f"{where} {key[0]} {key[1] or ''}: two rows apply on the same day")

    registrations = {r.code for r in pack.registration_types()}
    tax_ids = {t.code for t in pack.tax_ids}
    schemes = {s.code for s in pack.e_invoice}
    for t in pack.tax_treatments:
        label = f"{where} treatment {t.code}"
        if not CODE.fullmatch(t.code):
            out.append(f"{label}: code is not UPPER_SNAKE")
        if t.legend_required and not (t.legend and t.legend.strip()):
            out.append(f"{label}: requires a legend but has none")
        if (t.kind is TreatmentKind.TAX) != (t.effect is not None):
            out.append(f"{label}: tax effect doesn't match its kind")
        out.extend(
            f"{label}: unknown registration {code}"
            for code in t.required_registrations
            if code not in registrations
        )
        out.extend(
            f"{label}: unknown buyer id {code}" for code in t.buyer_ids if code not in tax_ids
        )
        if t.e_invoice is not None and t.e_invoice not in schemes:
            out.append(f"{label}: unknown e-invoice scheme {t.e_invoice}")

    for s in pack.e_invoice:
        for phase in s.phases:
            if phase.currency is not None and not validate_currency(phase.currency).ok:
                out.append(f"{where} e-invoice {s.code}: {phase.currency} is not ISO 4217")

    for r in pack.retention:
        label = f"{where} retention {r.code}"
        if r.years < 1:
            out.append(f"{label}: years must be positive")
        if r.start not in StartEvent:
            out.append(f"{label}: unknown start event {r.start!r}")

    out.extend(
        f"{where}: unknown document type {code}"
        for code in sorted(set(document_types(pack)) - KNOWN_DOCUMENT_TYPES)
    )

    for c in pack.calendar:
        if pack.code != "EU" and c.holiday_country != pack.country and pack.country is not None:
            out.append(f"{where} calendar: holidays of {c.holiday_country}, not {pack.country}")
        if pack.code == "EU" and pack.member_state and c.holiday_country is None:
            out.append(f"{where} calendar: member state without its holiday country")

    if pack.residency is not None:
        unknown = set(pack.residency.suggested_cells) - set(KNOWN_CELLS)
        if not pack.residency.suggested_cells or unknown:
            out.append(f"{where} residency: suggested cells {sorted(unknown) or 'missing'}")

    for text in texts(pack):
        if AGENT_WORD.search(text) or "TODO" in text:
            out.append(f"{where}: copy says 'agent' or 'TODO': {text[:60]!r}")
        if text != text.strip() or not text:
            out.append(f"{where}: untrimmed or empty text {text[:60]!r}")
    out.extend(no_rule_problems(pack))  # --- #21 pack tiers
    out.extend(export_control_problems(pack))  # --- #109 export-control contracts
    return out


# --- #21 pack tiers
def no_rule_problems(pack: CountryPack) -> list[str]:
    """`NoRule` facts (ADR 0300): a code listed once per member state, a provenance with its
    sources, a topic a tier row reads, no pack data of the kind it says doesn't exist, and a
    statement that reads well."""
    from app.packs.coverage import NO_RULE_ROWS, no_rule_contradicts
    from app.packs.facts import NO_RULE_TOPICS

    out: list[str] = []
    where = pack.code + (f"/{pack.member_state}" if pack.member_state else "")
    seen: set[tuple[str, str | None]] = set()
    for n in pack.no_rules:
        label = f"{where} no_rule {n.code}"
        if (n.code, n.member_state) in seen:
            out.append(f"{label}: code listed twice")
        seen.add((n.code, n.member_state))
        if not CODE.fullmatch(n.code):
            out.append(f"{label}: code is not UPPER_SNAKE")
        p = n.provenance
        if not p.sources or not all(s.strip() for s in p.sources):
            out.append(f"{label}: no source")
        if p.status is FactStatus.VERIFIED and not any(s.startswith("https://") for s in p.sources):
            out.append(f"{label}: verified without a primary-source URL")
        if p.status is FactStatus.TO_VERIFY and not (p.verify and p.verify.strip()):
            out.append(f"{label}: to verify without saying what")
        if n.topic not in NO_RULE_TOPICS:
            out.append(f"{label}: unknown topic {n.topic!r}")
        elif n.topic not in NO_RULE_ROWS:
            out.append(f"{label}: no tier row reads a NoRule on {n.topic}")
        elif no_rule_contradicts(pack, n):
            out.append(f"{label}: NoRule contradicts the pack's data on {n.topic}")
        text = n.statement
        if not text or text != text.strip() or AGENT_WORD.search(text) or "TODO" in text:
            out.append(f"{label}: statement is empty, untrimmed or says 'agent' or 'TODO'")
    return out


# --- #109 export-control contracts
def export_control_problems(pack: CountryPack) -> list[str]:
    """Export-control regimes (ADR 0284): a code listed once per member state at a time, a code
    pattern that compiles and accepts no empty code, a not-listed code the pattern doesn't take, a
    legend treatment that exists in the pack as an export-control treatment, and copy that reads
    well."""
    from app.packs.facts import EXPORT_CONTROL_LIST_VERSION_MAX, ExportControlRegime

    out: list[str] = []
    where = pack.code + (f"/{pack.member_state}" if pack.member_state else "")
    regimes = pack.export_control_regimes
    for i, a in enumerate(regimes):
        for b in regimes[i + 1 :]:
            if (a.code, a.member_state) == (b.code, b.member_state) and overlapping(a, b):
                out.append(f"{where} export_control_regime {a.code}: listed twice")
    for r in regimes:
        label = f"{where} export_control_regime {r.code}"
        if not isinstance(r, ExportControlRegime):
            out.append(f"{label}: not an ExportControlRegime")
            continue
        if not CODE.fullmatch(r.code):
            out.append(f"{label}: code is not UPPER_SNAKE")
        pattern = r.code_pattern
        try:
            compiled = re.compile(pattern.pattern if isinstance(pattern, re.Pattern) else pattern)
        except (re.error, TypeError):
            out.append(f"{label}: code pattern doesn't compile")
        else:
            if not compiled.pattern or compiled.match("") is not None:
                out.append(f"{label}: code pattern accepts an empty code")
            elif r.not_listed_code is not None and compiled.match(r.not_listed_code):
                out.append(f"{label}: code pattern accepts the not-listed code")
        if len(r.list_version) > EXPORT_CONTROL_LIST_VERSION_MAX:
            out.append(f"{label}: list version longer than {EXPORT_CONTROL_LIST_VERSION_MAX}")
        if len(set(r.general_licences)) != len(r.general_licences):
            out.append(f"{label}: a general licence is listed twice")
        if r.legend_treatment is not None:
            treatments = [
                t
                for t in pack.tax_treatments
                if t.code == r.legend_treatment and t.member_state in (None, r.member_state)
            ]
            if not treatments:
                out.append(f"{label}: unknown legend treatment {r.legend_treatment}")
            elif any(t.kind is not TreatmentKind.EXPORT_CONTROL for t in treatments):
                out.append(
                    f"{label}: legend treatment {r.legend_treatment} is not an export-control"
                    " treatment"
                )
        for text in (r.name, r.authority, r.list_name, r.list_version, *r.notes):
            if not text or text != text.strip() or AGENT_WORD.search(text) or "TODO" in text:
                out.append(f"{label}: copy is empty, untrimmed or says 'agent' or 'TODO'")
    return out
