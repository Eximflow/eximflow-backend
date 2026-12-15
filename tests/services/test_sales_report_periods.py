"""The sales report's period maths (#299, ADR 0394): the current window (default: this quarter to
date) and the window it is compared with, plus the catalogue entry's shape."""

from __future__ import annotations

from datetime import date

import pytest

from app.core.exceptions import ValidationFailedError
from app.core.report_constants import FilterType, ReportKey, SalesCompare, SalesDimension
from app.core.reports import (
    CATALOGUE,
    DateRange,
    SalesWindows,
    Visibility,
    parse_request,
    quarter_start,
    sales_month_shift,
    sales_windows,
    visible,
    year_earlier,
)
from app.repositories.reports.sources import SALES_RATE_MAX_AGE_DAYS, SALES_RATE_PREFERENCE
from app.services.payments.ageing import REPORT_RATE_MAX_AGE_DAYS, SOURCE_PREFERENCE

TODAY = date(2026, 12, 3)


@pytest.mark.parametrize(
    ("on", "start"),
    [
        (date(2026, 1, 1), date(2026, 1, 1)),
        (date(2026, 3, 31), date(2026, 1, 1)),
        (date(2026, 4, 1), date(2026, 4, 1)),
        (date(2026, 8, 15), date(2026, 7, 1)),
        (date(2026, 12, 31), date(2026, 10, 1)),
    ],
)
def test_quarter_start(on: date, start: date) -> None:
    assert quarter_start(on) == start


def test_year_earlier_clamps_leap_day() -> None:
    assert year_earlier(date(2028, 2, 29)) == date(2027, 2, 28)
    assert year_earlier(date(2026, 12, 3)) == date(2025, 12, 3)


def test_default_is_quarter_to_date_against_as_many_days_before() -> None:
    w = sales_windows(TODAY, None)
    assert (w.start, w.end) == (date(2026, 10, 1), TODAY)
    days = (w.end - w.start).days + 1
    assert w.previous_end == date(2026, 9, 30)
    assert w.previous_start is not None
    assert (w.previous_end - w.previous_start).days + 1 == days


def test_full_quarter_compares_with_the_previous_quarter() -> None:
    w = sales_windows(TODAY, DateRange(date(2026, 10, 1), date(2026, 12, 31)))
    # 92 days before 1 October are exactly July to September.
    assert (w.previous_start, w.previous_end) == (date(2026, 7, 1), date(2026, 9, 30))


def test_previous_year_uses_the_same_dates() -> None:
    w = sales_windows(
        TODAY, DateRange(date(2026, 10, 1), date(2026, 12, 3)), SalesCompare.PREVIOUS_YEAR
    )
    assert (w.previous_start, w.previous_end) == (date(2025, 10, 1), date(2025, 12, 3))


def test_none_has_no_previous_window() -> None:
    w = sales_windows(TODAY, None, SalesCompare.NONE)
    assert (w.previous_start, w.previous_end) == (None, None)
    assert w.compare is SalesCompare.NONE


@pytest.mark.parametrize(
    ("period", "start", "end"),
    [
        # No start: the first day of the end's quarter.
        (DateRange(None, date(2026, 8, 20)), date(2026, 7, 1), date(2026, 8, 20)),
        # No end: up to today.
        (DateRange(date(2026, 11, 1), None), date(2026, 11, 1), TODAY),
        # No end and a start after today: a one-day window.
        (DateRange(date(2027, 1, 5), None), date(2027, 1, 5), date(2027, 1, 5)),
        # A single day compares with the day before.
        (DateRange(TODAY, TODAY), TODAY, TODAY),
    ],
)
def test_open_ended_periods(period: DateRange, start: date, end: date) -> None:
    w = sales_windows(TODAY, period)
    assert (w.start, w.end) == (start, end)
    assert w.previous_end is not None
    assert w.previous_start is not None
    assert (w.previous_end - w.previous_start) == (w.end - w.start)


def test_rate_rule_mirrors_the_report_rate() -> None:
    assert tuple(s.value for s in SOURCE_PREFERENCE) == SALES_RATE_PREFERENCE
    assert REPORT_RATE_MAX_AGE_DAYS == SALES_RATE_MAX_AGE_DAYS


def test_catalogue_entry() -> None:
    report = CATALOGUE[ReportKey.SALES]
    assert report.screen == "RPT-11"
    assert report.group_as_parameter
    assert [c.key for c in report.columns] >= [
        "dimension",
        "orders",
        "last_order",
        "quantity",
        "unit",
        "value_base",
        "previous_base",
        "change",
        "share",
    ]
    assert {g.key for g in report.groups} == {d.value for d in SalesDimension}
    filters = {f.key: f for f in report.filters}
    search = filters.pop("q")
    assert search.type is FilterType.TEXT
    assert search.columns == ("dimension",)
    assert not search.parameter
    assert set(filters) == {
        "period",
        "compare",
        "country",
        "category",
        "salesperson",
        "dimension",
    }
    assert set(filters["dimension"].options or {}) == {d.value for d in SalesDimension}
    assert all(f.parameter for f in filters.values())
    assert filters["salesperson"].type is FilterType.USER
    assert str(report.default_sort) == "-value_base"
    # Trade readers without finance see the rows, not the money.
    shown = visible(report, Visibility(costs=False, amounts=False))
    assert {c.key for c in shown.columns} == {
        "dimension",
        "orders",
        "last_order",
        "quantity",
        "unit",
    }


def test_group_by_and_compare_parse() -> None:
    report = CATALOGUE[ReportKey.SALES]
    req = parse_request(report, {"compare": "previous_year"}, "country", None)
    assert req.filters["compare"] == ("previous_year",)
    assert req.group is not None
    assert req.group.key == "country"
    # The comparison takes one value.
    with pytest.raises(ValidationFailedError):
        parse_request(report, {"compare": ["previous_year", "none"]}, None, None)


@pytest.mark.parametrize(
    ("period", "compare", "months"),
    [
        # A whole quarter against the one before: 3 months.
        (DateRange(date(2026, 10, 1), date(2026, 12, 31)), SalesCompare.PREVIOUS_PERIOD, 3),
        # Two whole months (61 days) against August and September.
        (DateRange(date(2026, 10, 1), date(2026, 11, 30)), SalesCompare.PREVIOUS_PERIOD, 2),
        # Quarter to date: the previous window starts on 31 July, months can't line up.
        (DateRange(date(2026, 10, 1), date(2026, 12, 1)), SalesCompare.PREVIOUS_PERIOD, None),
        # November (30 days) against 2 to 31 October.
        (DateRange(date(2026, 11, 1), date(2026, 11, 30)), SalesCompare.PREVIOUS_PERIOD, None),
        (DateRange(date(2026, 10, 1), date(2026, 12, 1)), SalesCompare.PREVIOUS_YEAR, 12),
        # Longer than a year: the windows overlap.
        (DateRange(date(2025, 7, 1), date(2026, 12, 31)), SalesCompare.PREVIOUS_YEAR, None),
        (DateRange(date(2026, 10, 1), date(2026, 12, 31)), SalesCompare.NONE, None),
    ],
)
def test_month_shift(period: DateRange, compare: SalesCompare, months: int | None) -> None:
    assert sales_month_shift(sales_windows(TODAY, period, compare)) == months


def test_month_shift_without_a_previous_window() -> None:
    w = SalesWindows(date(2026, 10, 1), date(2026, 12, 31), SalesCompare.PREVIOUS_PERIOD)
    assert sales_month_shift(w) is None


def test_category_takes_several_values() -> None:
    report = CATALOGUE[ReportKey.SALES]
    req = parse_request(report, {"category": ["chemicals", "textiles"]}, None, None)
    assert req.filters["category"] == ("chemicals", "textiles")
    with pytest.raises(ValidationFailedError):
        parse_request(report, {"dimension": ["product", "buyer"]}, None, None)
