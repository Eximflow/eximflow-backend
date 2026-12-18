"""What an onboarding reading may name, and how its output becomes raw proposals (#687, ADR 0724).

Pure: no database, no router. The model reads one old trade document into `form_draft.v1` fields
on the read paths below (narrowed per call, so it cannot name any other field); code then keeps
a value only when

- text path: one of its quotes is found verbatim (`checks.quote_found`) in the page block its
  `source_ref` names; vision path: the quote can't be located on the image, so it must name an
  offered page and contain the value (as `checks.read_vision`), and confidence is capped at
  `checks.VISION_CONFIDENCE_CAP`. The evidence page is the one the `source_ref` names;
- it parses with the path's parser (`checks.parse_value`; a country name the ISO parser refuses
  goes through the importers' `parse_country`; a role must be one of `ROLE_VALUES`);
- neither it nor the quote kept for it looks like a bank account or IBAN
  (`checks.has_bank_details`): bank values are read by rules only (#688), never by a model.

Parties and products are grouped by their index. The customer's own company (its name matches
one of `company_names`; an `exporter` role alone is not enough) never becomes a party proposal:
its tax id becomes a `company_registration` raw proposal (the type is decided by #689). An
`exporter` with another name is an ordinary party without a role.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from app.ai.drafts.checks import (
    VISION_CONFIDENCE_CAP,
    has_bank_details,
    parse_value,
    quote_found,
)
from app.ai.drafts.kinds import Parser
from app.ai.schemas.form_draft import FormDraft, FormDraftField
from app.core.onboarding_constants import ProposalKind, ProposalSource
from app.services.imports.dedupe import NAME_THRESHOLD, name_similarity
from app.services.imports.values import parse_country
from app.services.onboarding.handlers import EvidenceItem, FileFacts, RawProposal

PARTY_LIMIT: Final = 6
PRODUCT_LIMIT: Final = 16
PARTY_FIELDS: Final = (
    "role",
    "legal_name",
    "address_line1",
    "address_line2",
    "city",
    "region",
    "postal_code",
    "country",
    "tax_id",
    "email",
    "phone",
    "contact_name",
    "website",
)
PRODUCT_FIELDS: Final = ("name", "sku", "hs_code", "unit", "origin_country", "default_packing")
DOCUMENT_FIELDS: Final = (
    "type",
    "number",
    "date",
    "currency",
    "incoterm",
    "incoterm_place",
    "port_of_loading",
    "port_of_discharge",
    "payment_terms",
)
ROLE_VALUES: Final = (
    "exporter",
    "buyer",
    "consignee",
    "notify_party",
    "supplier",
    "manufacturer",
    "forwarder",
    "customs_broker",
    "other",
)
ROLE_TO_PARTY_ROLE: Final[dict[str, str]] = {
    "buyer": "customer",
    "consignee": "consignee",
    "notify_party": "notify_party",
    "supplier": "supplier",
    "manufacturer": "supplier",
    "forwarder": "freight_forwarder",
    "customs_broker": "customs_broker",
    "other": "other",
}
_REF_PAGE: Final = re.compile(r"#p(\d+)$")

_FIELD_PARSERS: Final[dict[str, Parser]] = {
    "email": Parser.EMAIL,
    "phone": Parser.PHONE,
    "country": Parser.COUNTRY,
    "origin_country": Parser.COUNTRY,
    "website": Parser.DOMAIN,
    "currency": Parser.CURRENCY,
}
# Every read field name -> its parser (everything not listed above is TEXT).
PARSERS: Final[dict[str, Parser]] = {
    name: _FIELD_PARSERS.get(name, Parser.TEXT)
    for name in dict.fromkeys((*PARTY_FIELDS, *PRODUCT_FIELDS, *DOCUMENT_FIELDS))
}
# Read field -> proposal value key (ImportField values; `role` lands on `roles`).
_PARTY_KEYS: Final[dict[str, str]] = {f: ("roles" if f == "role" else f) for f in PARTY_FIELDS}


def read_paths() -> tuple[str, ...]:
    """`parties.{0..5}.<f>`, `products.{0..15}.<f>`, `document.<f>`: 183 paths."""
    return (
        *(f"parties.{n}.{f}" for n in range(PARTY_LIMIT) for f in PARTY_FIELDS),
        *(f"products.{n}.{f}" for n in range(PRODUCT_LIMIT) for f in PRODUCT_FIELDS),
        *(f"document.{f}" for f in DOCUMENT_FIELDS),
    )


@dataclass(frozen=True, slots=True)
class _Kept:
    value: str
    confidence: float
    evidence: tuple[tuple[str, int | None], ...]  # (quote, page)


@dataclass(slots=True)
class _Group:
    fields: dict[str, _Kept] = field(default_factory=dict)


def ref_page(ref: str) -> int | None:
    """The page a `source_ref` names (`file:<id>#p<n>` -> n), or None."""
    match = _REF_PAGE.search(ref)
    return int(match.group(1)) if match else None


def _check(
    f: FormDraftField, name: str, blocks: Mapping[str, str] | None, vision: bool
) -> _Kept | None:
    """The field's parsed value with its kept quotes, or None when it is dropped. The evidence
    page is the one its `source_ref` names, never the model's `page`."""
    if f.value is None:
        return None
    source = blocks or {}
    if vision:
        # The quote can't be located on an image: it must name an offered page and contain the
        # value (as `checks.read_vision`, #604).
        quotes = tuple(
            dict.fromkeys(
                (e.quote, ref_page(e.source_ref))
                for e in f.evidence
                if e.source_ref in source and quote_found(f.value, e.quote)
            )
        )
        confidence = min(f.confidence, VISION_CONFIDENCE_CAP)
    else:
        quotes = tuple(
            dict.fromkeys(
                (e.quote, ref_page(e.source_ref))
                for e in f.evidence
                if e.source_ref in source and quote_found(e.quote, source[e.source_ref])
            )
        )
        confidence = f.confidence
    # A quote holding bank details is never stored as evidence (it is not encrypted).
    quotes = tuple(q for q in quotes if not has_bank_details(q[0]))
    if not quotes:
        return None
    # Once the name itself is grounded, retain exact cross-references as
    # supporting evidence. They cannot establish a legal name on their own.
    if vision and name == "legal_name":
        refs = tuple(
            (e.quote, ref_page(e.source_ref))
            for e in f.evidence
            if e.source_ref in source
            and " ".join(e.quote.casefold().split())
            in {"same as buyer", "consignee same as buyer", "notify party same as buyer"}
        )
        quotes = tuple(dict.fromkeys(quotes + refs))
    parser = PARSERS[name]
    value = parse_value(parser, f.value)
    if value is None and parser is Parser.COUNTRY:
        # Documents print country names ("Hamburg, Germany"): the importers' lookup maps them.
        value = parse_country(f.value)
    if value is None or has_bank_details(value):
        return None
    if name == "role":
        value = value.lower()
        if value not in ROLE_VALUES:
            return None
    return _Kept(value, round(confidence, 4), quotes)


def _is_self(group: _Group, company_names: Sequence[str]) -> bool:
    """The customer's own company: its name matches one of the workspace's names (dedupe's
    normalisation). An `exporter` role alone is not enough: a supplier's or an injected tax id must
    never land on the customer's own record."""
    name = group.fields["legal_name"].value
    return any(name_similarity(name, own) >= NAME_THRESHOLD for own in company_names if own)


def _evidence(key: str, kept: _Kept) -> list[EvidenceItem]:
    return [EvidenceItem(field=key, quote=q, page=p) for q, p in kept.evidence]


def _party(group: _Group) -> RawProposal:
    values: dict[str, str] = {}
    evidence: list[EvidenceItem] = []
    confidence: dict[str, float] = {}
    for name, kept in group.fields.items():
        key = _PARTY_KEYS[name]
        if name == "role":
            role = ROLE_TO_PARTY_ROLE.get(kept.value)
            if role is None:  # an `exporter` that is not the customer's company: no role
                continue
            values[key] = role
        else:
            values[key] = kept.value
        evidence.extend(_evidence(key, kept))
        confidence[key] = kept.confidence
    return RawProposal(
        kind=ProposalKind.PARTY,
        source=ProposalSource.AI,
        values=values,
        evidence=tuple(evidence),
        field_confidence=confidence,
    )


def _registration(group: _Group, home_country: str) -> RawProposal | None:
    tax_id = group.fields.get("tax_id")
    if tax_id is None:
        return None
    country = group.fields.get("country")
    values = {"number": tax_id.value, "country": country.value if country else home_country}
    evidence = _evidence("number", tax_id)
    confidence = {"number": tax_id.confidence}
    if country is not None:
        evidence.extend(_evidence("country", country))
        confidence["country"] = country.confidence
    return RawProposal(
        kind=ProposalKind.COMPANY_REGISTRATION,
        source=ProposalSource.AI,
        values=values,
        evidence=tuple(evidence),
        field_confidence=confidence,
    )


def _product(group: _Group) -> RawProposal:
    evidence: list[EvidenceItem] = []
    for name, kept in group.fields.items():
        evidence.extend(_evidence(name, kept))
    return RawProposal(
        kind=ProposalKind.PRODUCT,
        source=ProposalSource.AI,
        values={name: kept.value for name, kept in group.fields.items()},
        evidence=tuple(evidence),
        field_confidence={name: kept.confidence for name, kept in group.fields.items()},
    )


def _resolve_buyer(rows: list[RawProposal], pages: Mapping[str, str]) -> list[RawProposal]:
    """Only an explicit, unambiguous reference within one verified text page."""
    if len(pages) != 1:
        return rows
    buyers = [
        r for r in rows if r.kind == ProposalKind.PARTY and r.values.get("roles") == "customer"
    ]
    if len(buyers) != 1 or not buyers[0].values.get("country"):
        return rows
    buyer = buyers[0]
    lines = [line.strip().casefold() for line in next(iter(pages.values())).splitlines()]
    name = buyer.values["legal_name"]
    if lines.count("buyer") != 1 or lines[lines.index("buyer") + 1 :][:1] != [name.casefold()]:
        return rows
    roles = ["customer"]
    evidence = list(buyer.evidence)
    scores = dict(buyer.field_confidence)
    kept = []
    for r in rows:
        role = r.values.get("roles", "")
        label = role.replace("_", " ")
        if (
            r.kind == ProposalKind.PARTY
            and role in ("consignee", "notify_party")
            and set(r.values) == {"legal_name", "roles"}
            and r.values["legal_name"] == name
            and lines.count(label) == 1
            and lines[lines.index(label) + 1 :][:1] == ["same as buyer"]
            and any(
                e.field == "roles"
                and e.quote.casefold().split() == [*label.split(), "same", "as", "buyer"]
                for e in r.evidence
            )
        ):
            if role not in roles:
                roles.append(role)
            evidence.extend(e for e in r.evidence if e.field == "roles")
            scores["roles"] = min(scores["roles"], *r.field_confidence.values())
        else:
            kept.append(r)
    if len(roles) > 1:
        kept[kept.index(buyer)] = replace(
            buyer,
            values={**buyer.values, "roles": ", ".join(roles)},
            evidence=tuple(evidence),
            field_confidence=scores,
        )
    return kept


def _merge_scan_parties(rows: list[RawProposal]) -> list[RawProposal]:
    """Fold exact repeated names only when one complete identity anchors the scan."""
    result = list(rows)
    for name in {r.values.get("legal_name") for r in rows if r.kind == ProposalKind.PARTY}:
        if not name:
            continue
        matches = [
            r for r in rows if r.kind == ProposalKind.PARTY and r.values.get("legal_name") == name
        ]
        anchors = [r for r in matches if r.values.get("country")]
        if len(matches) < 2 or not anchors:
            continue
        anchor = anchors[0]
        if anchor.values.get("roles") != "customer":
            continue
        # A shared name alone is not proof that two scan entries are the same party.
        if any(
            not any(
                (e.field == "legal_name" and e.quote.casefold().startswith("buyer\n"))
                or " ".join(e.quote.casefold().split())
                in {"same as buyer", "consignee same as buyer", "notify party same as buyer"}
                for e in r.evidence
            )
            for r in matches
            if r is not anchor
        ):
            continue
        if any(
            v != anchor.values.get(k) for r in matches for k, v in r.values.items() if k != "roles"
        ):
            continue
        roles = list(dict.fromkeys(r.values["roles"] for r in matches if r.values.get("roles")))
        values = dict(anchor.values)
        scores = dict(anchor.field_confidence)
        if roles:
            values["roles"] = ", ".join(roles)
            scores["roles"] = min(
                r.field_confidence.get("roles", 0.0) for r in matches if r.values.get("roles")
            )
        combined = replace(
            anchor,
            values=values,
            field_confidence=scores,
            evidence=tuple(e for r in matches for e in r.evidence),
        )
        index = result.index(matches[0])
        result = [r for r in result if r not in matches]
        result.insert(index, combined)
    return result


def assemble(
    draft: FormDraft,
    *,
    blocks: Mapping[str, str] | None,
    vision: bool,
    company_names: Sequence[str],
    home_country: str,
) -> tuple[list[RawProposal], FileFacts]:
    """Raw proposals and the document's own facts from a reading. `blocks`: the offered page
    blocks keyed by their `source_ref`; on the text path their text (quotes are found in it), on
    the vision path only the keys count (a quote must name an offered page)."""
    allowed = set(read_paths())
    parties: dict[int, _Group] = {}
    products: dict[int, _Group] = {}
    document: dict[str, str] = {}
    seen: set[str] = set()
    for f in draft.fields:
        if f.path not in allowed or f.path in seen:
            continue
        seen.add(f.path)
        head, *rest = f.path.split(".")
        name = rest[-1]
        kept = _check(f, name, blocks, vision)
        if kept is None:
            continue
        if head == "document":
            document[name] = kept.value
            continue
        groups = parties if head == "parties" else products
        groups.setdefault(int(rest[0]), _Group()).fields[name] = kept

    proposals: list[RawProposal] = []
    registrations: set[tuple[str, str]] = set()
    for _, group in sorted(parties.items()):
        if "legal_name" not in group.fields:
            continue
        if not _is_self(group, company_names):
            proposals.append(_party(group))
            continue
        reg = _registration(group, home_country)
        if reg is None:
            continue
        key = (reg.values["number"], reg.values["country"])
        if key not in registrations:
            registrations.add(key)
            proposals.append(reg)
    if vision and blocks and len(blocks) == 1:
        proposals = _merge_scan_parties(proposals)
    if not vision and blocks:
        proposals = _resolve_buyer(proposals, blocks)
    proposals.extend(_product(g) for _, g in sorted(products.items()) if "name" in g.fields)
    facts = FileFacts(
        doc_type=document.get("type"),
        number=document.get("number"),
        date=document.get("date"),
        currency=document.get("currency"),
        incoterm=document.get("incoterm"),
        incoterm_place=document.get("incoterm_place"),
        port_of_loading=document.get("port_of_loading"),
        port_of_discharge=document.get("port_of_discharge"),
        payment_terms=document.get("payment_terms"),
    )
    return proposals, facts
