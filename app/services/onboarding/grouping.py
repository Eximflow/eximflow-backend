"""Which raw proposals are the same record, and the best value per field of a group (ADR 0724,
#689). Pure: no I/O, no database, no model. Values are untrusted text and only ever compared.

A group key says "these rows describe one record". Bank rows carry a hash instead of the account
identifier: `group_key` is stored in clear text (the values of a bank row are encrypted at rest).
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from app.core.onboarding_constants import PROPOSAL_FIELDS, ProposalKind
from app.packs.base import normalize_tax_id
from app.services.imports.dedupe import NAME_THRESHOLD, name_similarity, normalize_name
from app.services.imports.values import parse_country, parse_roles
from app.validators.banking import normalize_iban

MAX_KEY = 300  # `onboarding_proposals.group_key`
MAX_EVIDENCE_PER_FIELD: Final = 3
# What an inferred value (from document terms, or generated) is worth.
INFERRED_CONFIDENCE: Final = 0.5

_SKU_SEPARATORS = re.compile(r"\s+")
_NON_ALNUM = re.compile(r"[^A-Z0-9]")


def effective_values(values: Mapping[str, str], edits: Mapping[str, str]) -> dict[str, str]:
    """`values` with a person's `edits` applied (`""` removes a field). Blank values are dropped."""
    out = {k: v.strip() for k, v in values.items() if v and v.strip()}
    for name, value in edits.items():
        text = (value or "").strip()
        if text:
            out[name] = text
        else:
            out.pop(name, None)
    return out


def country_of(values: Mapping[str, str], home_country: str) -> str:
    """The record's country as an ISO code; the workspace's own when it is missing or unknown."""
    raw = values.get("country", "")
    return (parse_country(raw) if raw else None) or home_country


def hs6(hs_code: str | None) -> str:
    return re.sub(r"\D", "", hs_code or "")[:6]


def sku_key(sku: str) -> str:
    """A printed SKU as compared: upper case, runs of spaces become `-`."""
    return _SKU_SEPARATORS.sub("-", sku.strip().upper())


def account_number_key(raw: str) -> str:
    return _NON_ALNUM.sub("", raw.upper())


def _hash(salt: str, secret: bytes | None, prefix: str, identifier: str) -> str:
    message = f"{salt}|{prefix}|{identifier}".encode()
    if secret:
        digest = hmac.new(secret, message, hashlib.sha256).hexdigest()
    else:
        digest = hashlib.sha256(message).hexdigest()
    return f"{prefix}:{digest}"


def group_key(
    kind: ProposalKind,
    values: Mapping[str, str],
    home_country: str,
    *,
    salt: str = "",
    secret: bytes | None = None,
) -> str | None:
    """The key rows of one record share, or None when nothing identifies the row (it stays alone).

    Bank identifiers are keyed with `secret` (a server secret, an HMAC) when there is one, else
    hashed with `salt` (the workspace id)."""
    match kind:
        case ProposalKind.PARTY:
            country = country_of(values, home_country)
            tax = normalize_tax_id(values.get("tax_id", ""))
            if tax:
                return f"tax:{country}:{tax}"[:MAX_KEY]
            name = normalize_name(values.get("legal_name", ""))
            return f"name:{country}:{name}"[:MAX_KEY] if name else None
        case ProposalKind.PRODUCT:
            sku = values.get("sku", "").strip()
            if sku:
                return f"sku:{sku_key(sku)}"[:MAX_KEY]
            name = normalize_name(values.get("name", ""))
            return f"name:{name}:{hs6(values.get('hs_code'))}"[:MAX_KEY] if name else None
        case ProposalKind.COMPANY_REGISTRATION:
            number = normalize_tax_id(values.get("number", ""))
            if not number:
                return None
            return f"reg:{country_of(values, home_country)}:{number}"[:MAX_KEY]
        case ProposalKind.COMPANY_BANK_ACCOUNT:
            iban = normalize_iban(values.get("iban", ""))
            if iban:
                return _hash(salt, secret, "iban", iban)
            account = account_number_key(values.get("account_number", ""))
            return _hash(salt, secret, "acct", account) if account else None
        case ProposalKind.NUMBERING_SERIES:
            key = values.get("key", "").strip()
            return f"num:{key}"[:MAX_KEY] if key else None


@dataclass(frozen=True, slots=True)
class PartyCandidate:
    """What the fuzzy match compares: a group's name, country and the distinct tax ids of the
    rows that joined it (normalised; empty while no row has one)."""

    key: str
    legal_name: str
    country: str
    tax_ids: frozenset[str] = frozenset()


def fuzzy_party_match(
    legal_name: str, country: str, tax_id: str, candidates: Sequence[PartyCandidate]
) -> str | None:
    """The key of the one group of the same country whose name is within `NAME_THRESHOLD`.

    Two different tax ids are two companies, whatever their names look like: a row whose tax id
    is not in a group's non-empty set is refused by that group, so a group never holds two. When
    two or more groups fit (a name-only row between two tax-id groups) the row stays unmerged:
    the answer never depends on row order."""
    wanted = normalize_tax_id(tax_id)
    fits = [
        c
        for c in candidates
        if c.country == country
        and not (wanted and c.tax_ids and wanted not in c.tax_ids)
        and name_similarity(legal_name, c.legal_name) >= NAME_THRESHOLD
    ]
    return fits[0].key if len(fits) == 1 else None


@dataclass(frozen=True, slots=True)
class Member:
    """One raw row of a group, oldest first."""

    values: Mapping[str, str]
    field_confidence: Mapping[str, float]
    evidence: Sequence[Mapping[str, Any]]
    source: str
    file_id: str | None = None
    # Fields whose value was inferred (document terms), not read: they carry INFERRED_CONFIDENCE.
    inferred: frozenset[str] = frozenset()


@dataclass(slots=True)
class Merged:
    values: dict[str, str] = field(default_factory=dict)
    field_confidence: dict[str, float] = field(default_factory=dict)
    confidence: Decimal | None = None
    evidence: list[dict[str, Any]] = field(default_factory=list)
    occurrences: int = 1
    source: str = ""
    # Fields whose winning value is an inferred one.
    inferred: frozenset[str] = frozenset()


def _confidence(member: Member, name: str) -> float:
    # A row without a confidence (a Tally master, a rules row) is as sure as it gets.
    return member.field_confidence.get(name, 1.0)


def confidence_of(field_confidence: Mapping[str, float]) -> Decimal | None:
    """The lowest field confidence (None without any), as the column stores it."""
    if not field_confidence:
        return None
    return Decimal(str(round(min(field_confidence.values()), 3)))


def merge_members(kind: ProposalKind, members: Sequence[Member]) -> Merged:
    """Per field the value with the highest confidence (tie: the most frequent value, then the
    earliest row); the evidence of all rows, at most 3 items per field, best first."""
    allowed = PROPOSAL_FIELDS[kind]
    out = Merged(occurrences=len(members))
    inferred: set[str] = set()
    for name in allowed:
        having = [(i, m) for i, m in enumerate(members) if m.values.get(name, "").strip()]
        if not having:
            continue
        if kind == ProposalKind.PARTY and name == "roles":
            # Different roles can coexist. Preserve the strongest support for
            # each role and show the weakest of those scores for the set.
            scores: dict[str, float] = {}
            for _, member in having:
                for role in parse_roles(member.values[name]):
                    scores[role.value] = max(scores.get(role.value, 0.0), _confidence(member, name))
            if len(scores) > 1:
                out.values[name] = ", ".join(scores)
                if any(name in member.field_confidence for _, member in having):
                    out.field_confidence[name] = min(scores.values())
                if any(name in member.inferred for _, member in having):
                    inferred.add(name)
                continue
        top = max(_confidence(m, name) for _, m in having)
        frequency = Counter(m.values[name].strip() for _, m in having)
        _, winner = max(
            ((i, m) for i, m in having if _confidence(m, name) == top),
            key=lambda pair: (frequency[pair[1].values[name].strip()], -pair[0]),
        )
        out.values[name] = winner.values[name].strip()
        if name in winner.field_confidence:
            out.field_confidence[name] = winner.field_confidence[name]
        if name in winner.inferred:
            inferred.add(name)
    out.inferred = frozenset(inferred)
    out.confidence = confidence_of(out.field_confidence)
    out.evidence = _merge_evidence(members)
    out.source = "ai" if any(m.source == "ai" for m in members) else members[0].source
    return out


def _merge_evidence(members: Sequence[Member]) -> list[dict[str, Any]]:
    by_field: dict[str, list[tuple[float, int, dict[str, Any]]]] = {}
    seen: set[tuple[Any, ...]] = set()
    n = 0
    for member in members:
        for raw in member.evidence:
            item = dict(raw)
            if not item.get("file_id") and member.file_id:
                item["file_id"] = member.file_id
            ident = (item.get("file_id"), item.get("page"), item.get("field"), item.get("quote"))
            if ident in seen:
                continue
            seen.add(ident)
            name = str(item.get("field") or "")
            by_field.setdefault(name, []).append((_confidence(member, name), n, item))
            n += 1
    out: list[dict[str, Any]] = []
    for items in by_field.values():
        items.sort(key=lambda t: (-t[0], t[1]))
        out.extend(item for _, _, item in items[:MAX_EVIDENCE_PER_FIELD])
    return out
