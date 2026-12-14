"""`NameScreener` with the list index faked (ADR 0234 §5): one hit per listed entry, best first,
weak aliases only when exact, nothing screened without lists."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.core.screening_constants import MatchType, ScreeningListCode
from app.models.sanctions import Screening, ScreeningListVersion
from app.repositories.sanctions import CandidateName
from app.services.screening.engine import NameScreener, versions_key
from app.services.screening.service import _screening_read

VERSION = ScreeningListVersion(
    id=uuid.uuid4(),
    list_code="fake",
    version_label="synthetic-9",
    published_at=datetime(2026, 12, 1, tzinfo=UTC),
)


def test_screening_coverage_reports_missing_enabled_lists_for_each_run() -> None:
    enabled = frozenset({"us_csl", "uk_sl", "eu_fsf", "ca_sema", "au_dfat"})
    run = Screening(
        id=uuid.uuid4(),
        party_id=uuid.uuid4(),
        trigger="manual",
        screened_names=["Synthetic"],
        status="clear",
        match_count=0,
        pending_count=0,
        confirmed_count=0,
        is_latest=True,
        screened_at=datetime(2026, 12, 1, tzinfo=UTC),
        lists=[],
    )
    for code in ("us_csl", "uk_sl", "eu_fsf", "ca_sema", "au_dfat"):
        run.lists.append(
            {
                "list_code": code,
                "list_name": code,
                "version_id": str(uuid.uuid4()),
                "version_label": "1",
            }
        )
        if code == "uk_sl":
            assert _screening_read(run, enabled).missing_list_codes == [
                "au_dfat",
                "ca_sema",
                "eu_fsf",
            ]
    assert _screening_read(run, enabled).missing_list_codes == []


def _candidate(
    name: str, ref: str, *, kind: str = "primary", strength: str = "strong"
) -> CandidateName:
    return CandidateName(
        name=name,
        kind=kind,
        strength=strength,
        entry_id=uuid.uuid4(),
        source_ref=ref,
        entity_type="entity",
        primary_name=f"Primary of {ref}",
        sub_list="SYN",
        programmes=["SYNTHETIC-1"],
        countries=["XX"],
        listed_on=None,
        fingerprint="f" * 64,
        list_code="fake",
        version_id=VERSION.id,
        version_label=VERSION.version_label,
    )


@dataclass
class FakeLists:
    versions: list[ScreeningListVersion] = field(default_factory=lambda: [VERSION])
    candidates_out: list[CandidateName] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def current_versions(self) -> list[ScreeningListVersion]:
        return self.versions

    async def candidates(self, **kw: Any) -> list[CandidateName]:
        self.calls.append(kw)
        return self.candidates_out


async def test_one_hit_per_entry_best_first() -> None:
    lists = FakeLists(
        candidates_out=[
            _candidate("Zorvanthe Petrotrade LLC", "A"),
            _candidate("Zorvan Petro Trading", "A", kind="alias"),
            _candidate("Zorvanthe Petrotrade Kolvex Holdings", "B"),
            _candidate("Unrelated Orvanto", "C"),
        ]
    )
    result = await NameScreener(lists, candidate_limit=50).screen_names(  # type: ignore[arg-type]
        ["Zorvanthe Petro-Trade Ltd"]
    )
    assert result.screened
    assert [x.list_code for x in result.lists] == [ScreeningListCode.FAKE]
    assert [(h.entry_ref, h.match_type) for h in result.hits] == [
        ("A", MatchType.EXACT),
        ("B", MatchType.POSSIBLE),
    ]
    assert result.hits[0].score == Decimal("1.0000")
    assert result.hits[0].matched_name == "Zorvanthe Petrotrade LLC"
    assert result.hits[0].version_label == "synthetic-9"
    [call] = lists.calls
    assert call["joined"] == "zorvanthepetrotrade"
    assert call["limit"] == 50


async def test_weak_aliases_count_only_when_exact() -> None:
    lists = FakeLists(
        candidates_out=[
            _candidate("Kolvex Orvanto", "W1", kind="alias", strength="weak"),
            _candidate("Kolvex Orvantos", "W2", kind="alias", strength="weak"),
        ]
    )
    result = await NameScreener(lists).screen_names(["KOLVEX ORVANTO"])  # type: ignore[arg-type]
    assert [h.entry_ref for h in result.hits] == ["W1"]


async def test_blank_and_repeated_names_are_screened_once() -> None:
    lists = FakeLists()
    await NameScreener(lists).screen_names(["Kolvex", "kolvex", "Kolvex", "  ", ""])  # type: ignore[arg-type]
    assert len(lists.calls) == 2  # "Kolvex" and "kolvex" are different inputs, same tokens


async def test_nothing_screened_without_lists() -> None:
    lists = FakeLists(versions=[])
    result = await NameScreener(lists).screen_names(["Kolvex"])  # type: ignore[arg-type]
    assert not result.screened
    assert result.hits == []
    assert lists.calls == []


def test_versions_key_is_order_free() -> None:
    a = ScreeningListVersion(id=uuid.uuid4(), list_code="uk_sl", version_label="x")
    b = ScreeningListVersion(id=uuid.uuid4(), list_code="us_csl", version_label="y")
    assert versions_key([a, b]) == versions_key([b, a])
    assert versions_key([a]) != versions_key([a, b])
