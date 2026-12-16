"""Duplicate detection for imported parties, products and contacts: tax id, email domain, fuzzy
name; SKU or same product; a party's contact with the same email or phone (ADR 0037, 0107).

Safer for customer data: a duplicate is reported and left alone (never merged or overwritten);
the person decides. Name matches only count within the same country, because "Global Trading LLC"
in Dubai and in Mumbai are different companies. Keys of rows earlier in the same file carry their
row number instead of an id. Reasons are codes of `copy.IMPORT_DUPLICATE_REASONS`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.core.text import ascii_fold
from app.packs.base import normalize_tax_id
from app.services.intake.screening import FREE_MAIL_DOMAINS

NAME_THRESHOLD = 0.92

# Legal-form words that don't distinguish companies (many jurisdictions).
LEGAL_FORMS = frozenset(
    {
        "ltd", "limited", "llc", "inc", "incorporated", "corp", "corporation", "co", "company",
        "gmbh", "ag", "kg", "ohg", "ug", "sa", "sarl", "sas", "srl", "spa", "bv", "nv", "plc",
        "pvt", "private", "pte", "pty", "llp", "lp", "fze", "fzc", "fzco", "fzllc", "est",
        "establishment", "the", "and", "ve", "y", "et", "und", "sl", "sae", "jsc", "ojsc",
        "pjsc", "kk", "oy", "ab", "as", "aps", "spzoo", "sp", "zoo", "ltda", "cia", "eireli",
    }
)  # fmt: skip


def normalize_name(name: str) -> str:
    # Dots go first so "G.m.b.H." and "S.A." collapse to their legal-form words.
    text = ascii_fold(name).casefold().replace("&", " and ").replace(".", "")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens = [t for t in text.split() if t not in LEGAL_FORMS]
    return " ".join(tokens)


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    direct = SequenceMatcher(None, na, nb).ratio()
    sorted_a, sorted_b = " ".join(sorted(na.split())), " ".join(sorted(nb.split()))
    tokens = SequenceMatcher(None, sorted_a, sorted_b).ratio()
    compact = SequenceMatcher(None, na.replace(" ", ""), nb.replace(" ", "")).ratio()
    return max(direct, tokens, compact)


def business_domain(email_or_domain: str | None) -> str | None:
    if not email_or_domain:
        return None
    domain = email_or_domain.rsplit("@", 1)[-1].strip().lower().removeprefix("www.")
    if "." not in domain or domain in FREE_MAIL_DOMAINS:
        return None
    return domain


@dataclass(frozen=True, slots=True)
class PartyKey:
    """What dedupe compares: an existing party, or a row about to be imported."""

    id: uuid.UUID | None
    legal_name: str
    country: str | None
    tax_ids: tuple[str, ...]
    domains: tuple[str, ...]
    row: int | None = None  # an earlier row of the same file, not yet created

    @property
    def label(self) -> str:
        return self.legal_name


def party_key(
    *,
    id: uuid.UUID | None,
    legal_name: str,
    country: str | None,
    tax_values: Iterable[str],
    domains: Iterable[str | None],
    row: int | None = None,
) -> PartyKey:
    return PartyKey(
        id=id,
        legal_name=legal_name,
        country=country,
        tax_ids=tuple(t for t in (normalize_tax_id(v) for v in tax_values) if len(t) >= 4),
        domains=tuple(d for d in (business_domain(x) for x in domains) if d),
        row=row,
    )


@dataclass(frozen=True, slots=True)
class Duplicate:
    of: PartyKey
    reason: str


def find_party_duplicate(candidate: PartyKey, existing: Sequence[PartyKey]) -> Duplicate | None:
    for other in existing:
        if set(candidate.tax_ids) & set(other.tax_ids):
            return Duplicate(other, "tax_id")
    # No tax ID matched. Keep distinct tax identities separate during review,
    # just as onboarding consolidation does, even for a shared domain or name.
    if candidate.tax_ids:
        existing = [other for other in existing if not other.tax_ids]
    for other in existing:
        if set(candidate.domains) & set(other.domains):
            return Duplicate(other, "email_domain")
    best: tuple[float, PartyKey] | None = None
    for other in existing:
        if candidate.country and other.country and candidate.country != other.country:
            continue
        score = name_similarity(candidate.legal_name, other.legal_name)
        if score >= NAME_THRESHOLD and (best is None or score > best[0]):
            best = (score, other)
    if best is not None:
        return Duplicate(best[1], "name")
    return None


@dataclass(frozen=True, slots=True)
class ProductKey:
    id: uuid.UUID | None
    sku: str
    name: str
    hs_code: str | None
    row: int | None = None

    @property
    def label(self) -> str:
        return self.sku


def find_product_duplicate(
    candidate: ProductKey, existing: Sequence[ProductKey]
) -> tuple[ProductKey, str] | None:
    sku = candidate.sku.strip().upper()
    for other in existing:
        if other.sku.strip().upper() == sku:
            return other, "sku"
    for other in existing:
        same_hs = candidate.hs_code and other.hs_code and candidate.hs_code[:6] == other.hs_code[:6]
        if same_hs and name_similarity(candidate.name, other.name) >= 0.97:
            return other, "product"
    return None


@dataclass(frozen=True, slots=True)
class ContactKey:
    """A party's contact: its email (lower case) and phone/WhatsApp numbers (E.164)."""

    id: uuid.UUID | None
    party_id: uuid.UUID
    name: str
    email: str | None
    phones: tuple[str, ...]
    row: int | None = None

    @property
    def label(self) -> str:
        return self.name


def contact_key(
    *,
    id: uuid.UUID | None,
    party_id: uuid.UUID,
    name: str,
    email: str | None,
    phones: Iterable[str | None],
    row: int | None = None,
) -> ContactKey:
    return ContactKey(
        id=id,
        party_id=party_id,
        name=name,
        email=email.strip().lower() if email and email.strip() else None,
        phones=tuple(dict.fromkeys(p for p in phones if p)),
        row=row,
    )


def find_contact_duplicate(
    candidate: ContactKey, existing: Sequence[ContactKey]
) -> tuple[ContactKey, str] | None:
    """Only contacts of the same party count: one person can't be two contacts of a company."""
    same_party = [o for o in existing if o.party_id == candidate.party_id]
    for other in same_party:
        if candidate.email and other.email == candidate.email:
            return other, "contact_email"
    for other in same_party:
        if set(candidate.phones) & set(other.phones):
            return other, "contact_phone"
    return None
