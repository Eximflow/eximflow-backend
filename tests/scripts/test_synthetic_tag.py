"""#1090: the synthetic workspace tag never trips the draft bank-details guard."""

from __future__ import annotations

from app.services.money_at_risk.ai import BANK_DETAILS
from tests.synthetic_tag import synthetic_tag


def test_tag_never_holds_nine_digits_in_a_row() -> None:
    for _ in range(10_000):
        tag = synthetic_tag()
        assert len(tag) == 10
        assert tag.isalpha()
        assert BANK_DETAILS.search(f"Synthetic Exports {tag}") is None
        assert BANK_DETAILS.search(f"owner-{tag}@example.test") is None


def test_tags_differ() -> None:
    assert len({synthetic_tag() for _ in range(100)}) == 100
