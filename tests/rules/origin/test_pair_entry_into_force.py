"""#941, hermetic: per-pair entry into force on the agreement model (key normalisation, lookup
in either order, refusals) and the shipped agreement files (no pair dates yet). Synthetic
agreements plus the real shipped files."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from app.rules.origin.loader import production_agreements
from app.rules.origin.model import Agreement


def agreement(**kw: Any) -> Agreement:
    data: dict[str, Any] = {
        "code": "SYNTH-PAIR",
        "name": "Synthetic pair agreement",
        "parties": ["IN", "EU", "JP", "GB"],
        "effective_from": "2020-01-01",
        "psr": [{"hs_prefix": "2905", "rule": "CTH"}],
    }
    data.update(kw)
    return Agreement.model_validate(data)


# ---------------------------------------------------------------- AC1: the model


def test_pair_keys_normalise_and_resolve_both_ways() -> None:
    a = agreement(
        party_entry_into_force={"GB": "2026-09-01"},
        pair_entry_into_force={"jp-gb": "2024-12-15", " GB-IN ": None, "de-Jp": "2021-02-01"},
    )
    assert a.pair_entry_into_force == {
        "GB-JP": date(2024, 12, 15),
        "GB-IN": None,
        "DE-JP": date(2021, 2, 1),
    }
    assert a.pair_in_force_from("JP", "GB") == (True, date(2024, 12, 15))
    assert a.pair_in_force_from("GB", "JP") == (True, date(2024, 12, 15))
    # A member state of a region party (EU) forms a pair.
    assert a.pair_in_force_from("JP", "DE") == (True, date(2021, 2, 1))
    # Listed as null: not in force between them.
    assert a.pair_in_force_from("IN", "GB") == (True, None)
    assert a.pair_in_force_from("GB", "IN") == (True, None)
    # Unlisted pair.
    assert a.pair_in_force_from("IN", "JP") == (False, None)
    assert a.pair_in_force_from("GB", "FR") == (False, None)
    assert Agreement.pair_key("JP", "GB") == "GB-JP"
    assert Agreement.pair_key("GB", "JP") == "GB-JP"
    # A pair date on effective_from is accepted; the per-party dates are untouched.
    on = agreement(pair_entry_into_force={"IN-JP": "2020-01-01"})
    assert on.pair_entry_into_force == {"IN-JP": date(2020, 1, 1)}
    assert a.in_force_from("GB") == date(2026, 9, 1)
    # Default: no pair dates.
    assert agreement().pair_entry_into_force == {}


@pytest.mark.parametrize(
    ("pairs", "phrase"),
    [
        # A region code is not a party country (per-member dates use the member codes).
        ({"EU-JP": "2021-01-01"}, "is not a pair of party countries"),
        ({"KR-EU": "2021-01-01"}, "is not a pair of party countries"),
        # A non-party.
        ({"GB-US": "2021-01-01"}, "is not a pair of party countries"),
        # The same country twice.
        ({"GB-GB": "2021-01-01"}, "is not a pair of party countries"),
        # Not two codes joined by `-`.
        ({"GBJP": "2021-01-01"}, "is not a pair of party countries"),
        ({"GB-JP-IN": "2021-01-01"}, "is not a pair of party countries"),
        ({"GB-": "2021-01-01"}, "is not a pair of party countries"),
        ({"GBR-JPN": "2021-01-01"}, "is not a pair of party countries"),
        # The same pair twice, in either order or case.
        ({"GB-JP": "2024-12-15", "JP-GB": "2025-01-01"}, "pair repeated"),
        ({"GB-JP": "2024-12-15", "gb-jp": None}, "pair repeated"),
        # Before the agreement's own effective_from.
        ({"GB-JP": "2019-12-31"}, "before effective_from"),
    ],
)
def test_invalid_pairs_are_refused(pairs: dict[str, Any], phrase: str) -> None:
    with pytest.raises(ValidationError, match=phrase):
        agreement(pair_entry_into_force=pairs)


# ---------------------------------------------------------------- AC2: shipped data unchanged


def test_no_shipped_agreement_has_pair_dates_yet() -> None:
    shipped = production_agreements().all()
    assert shipped
    for a in shipped:
        assert a.pair_entry_into_force == {}, a.code
    cptpp = production_agreements().get("CPTPP")
    assert cptpp is not None
    # The fail-safe per-party date stays until the pair data is loaded (follow-up).
    assert cptpp.in_force_from("GB") == date(2026, 9, 1)
