"""Dated tariff lines in the seed (ADR 0084 amendment): parents, duplicates and overlaps."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app.seed.reference import DATA_DIR, DATASETS, SeedDataError, TariffLineRow, read_all

HEADER = "country,code,valid_from,valid_to,schedule,description,unit,edition\n"


def _load(tmp_path: Path, *lines: str) -> list[TariffLineRow]:
    for ds in DATASETS:
        (tmp_path / ds.filename).write_bytes((DATA_DIR / ds.filename).read_bytes())
    (tmp_path / "tariff_lines.csv").write_text(HEADER + "\n".join(lines) + "\n", encoding="utf-8")
    return [r for r in read_all(tmp_path)["tariff_lines"] if isinstance(r, TariffLineRow)]


def _line(code: str, start: str, end: str = "") -> str:
    return f"IN,{code},{start},{end},ITC-HS,Test line,KGM,test"


def test_a_code_may_come_back_after_it_ended(tmp_path: Path) -> None:
    rows = _load(
        tmp_path,
        _line("03061720", "2024-01-01", "2024-12-31"),
        _line("03061720", "2025-01-01"),
    )
    assert [(r.valid_from, r.valid_to) for r in rows] == [
        (date(2024, 1, 1), date(2024, 12, 31)),
        (date(2025, 1, 1), None),
    ]


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([_line("03061720", "2024-01-01"), _line("03061720", "2025-01-01")], "overlapping dates"),
        (
            [_line("03061720", "2025-01-01"), _line("03061720", "2024-01-01", "2025-01-01")],
            "overlapping dates",  # the last day is inclusive; file order does not matter
        ),
        ([_line("03061720", "2024-01-01")] * 2, "duplicate key"),
        ([_line("03061720", "2025-01-01", "2024-12-31")], "valid_to is before valid_from"),
        ([_line("03990000", "2024-01-01")], "no parent in hs_headings"),
        ([_line("03061720", "")], "valid_from"),
    ],
)
def test_bad_periods_and_orphans_fail_the_file(
    tmp_path: Path, lines: list[str], message: str
) -> None:
    with pytest.raises(SeedDataError, match=message):
        _load(tmp_path, *lines)


def test_shipped_rice_lines_change_over_without_a_gap() -> None:
    rows = [r for r in read_all()["tariff_lines"] if isinstance(r, TariffLineRow)]
    rice = [r for r in rows if r.code.startswith("100630")]
    assert {r.code for r in rice if r.valid_to == date(2025, 4, 30)} == {
        "10063010",
        "10063020",
        "10063090",
    }
    assert len([r for r in rice if r.valid_from == date(2025, 5, 1) and not r.valid_to]) == 6
