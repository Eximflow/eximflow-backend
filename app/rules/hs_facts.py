"""The product facts HS classification reads, and their fingerprint (ADR 0084 amendment 2).

Pure. A changed fingerprint means a material fact changed since a decision, which reopens review.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Final

FACT_FIELDS: Final = (
    "name",
    "description",
    "technical_name",
    "cas_number",
    "grade",
    "customs_description",
)


def product_facts(product: object) -> dict[str, str]:
    """The stated facts, spaces collapsed; empty ones are left out."""
    out: dict[str, str] = {}
    for field in FACT_FIELDS:
        value = getattr(product, field, None)
        text = " ".join(str(value).split()) if value is not None else ""
        if text:
            out[field] = text
    return out


def facts_hash(facts: Mapping[str, str]) -> str:
    """Of the product's own facts only: a person's answers to questions don't change it."""
    payload = json.dumps({k: facts[k].casefold() for k in sorted(facts)}, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()
