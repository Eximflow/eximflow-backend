"""Report files (ADR 0111): typed XLSX, CSV and PDF from a report's rows, subtotals and totals.

- XLSX (openpyxl write-only): numbers are numbers, money cells carry a number format with the
  currency's minor units and code (`#,##0.00 "USD"`), quantities their unit, dates are dates and
  times are the workspace's local times; group headings, subtotal rows (one per currency or unit)
  and total rows are bold; a second sheet ("About") lists the report, filters, grouping, time
  zone, base currency and every exchange rate used. Text that a spreadsheet would run as a
  formula is neutralised.
- CSV: the rows only (a group column first when grouped), exact decimals, ISO dates and times.
- PDF: the same table as HTML through the document engine's sandboxed renderer, then the PDF
  renderer port (WeasyPrint in production).

The writer gets rows in report order (grouped rows are contiguous) and the totals of every group.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from decimal import Decimal
from functools import cache
from importlib import resources
from typing import IO, Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import Cell
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from app.clients.pdf.base import PdfRenderer, RenderedFile
from app.core import copy
from app.core.copy.report_schedule_dashboards import REPORT_SCHEDULE_DASHBOARDS
from app.core.record_constants import ExportFormat
from app.core.report_constants import ColumnType
from app.core.reports import Column, Group
from app.repositories.reports import Aggregate, Amount
from app.services.compose.rendering import render
from app.services.payments.money import digits
from app.services.report_service import cell as report_cell

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_BOLD = Font(bold=True)
_DATE = "yyyy-mm-dd"
_DATETIME = "yyyy-mm-dd hh:mm"
_NUMERIC = frozenset(
    {
        ColumnType.MONEY,
        ColumnType.QUANTITY,
        ColumnType.INTEGER,
        ColumnType.RATE,
        ColumnType.PERCENT,
    }
)

type Value = str | int | Decimal | date | datetime | None


def _write_cell(sheet: Any, value: Any) -> Cell:
    """openpyxl writes Decimal and date values natively (its stubs only list float and
    datetime)."""
    out: Cell = WriteOnlyCell(sheet, value=value)
    return out


def safe_text(value: str) -> str:
    return "'" + value if value.startswith(_FORMULA_START) else value


def money_format(currency: str | None) -> str:
    places = digits(currency) if currency else 2
    number = "#,##0" + ("." + "0" * places if places else "")
    return f'{number} "{currency}"' if currency else number


def quantity_format(value: Decimal, unit: str | None) -> str:
    exponent = value.normalize().as_tuple().exponent
    places = min(max(-exponent, 0), 4) if isinstance(exponent, int) else 4
    number = "#,##0" + ("." + "0" * places if places else "")
    return f'{number} "{unit}"' if unit else number


def money_text(amount: Decimal, currency: str | None) -> str:
    places = digits(currency) if currency else 2
    text = f"{amount:,.{places}f}"
    return f"{text} {currency}" if currency else text


def quantity_text(amount: Decimal, unit: str | None) -> str:
    text = f"{amount.normalize():,f}"
    return f"{text} {unit}" if unit else text


@dataclass(frozen=True)
class ReportLayout:
    """What a file shows: the columns (in order), the grouping and the About lines."""

    title: str
    columns: Sequence[Column]
    group: Group | None
    base_currency: str
    zone: tzinfo
    about: Sequence[tuple[str, str]]
    notes: Sequence[str] = ()
    meta_line: Sequence[str] = ()

    def dim_of(self, column: Column, raw: Mapping[str, Any]) -> str | None:
        """The currency of a money cell or the unit of a quantity cell."""
        if column.base_currency:
            return self.base_currency
        source = column.currency_column or column.unit_column
        value = raw.get(source) if source else None
        return str(value) if value is not None else None

    def display(self, column: Column, raw: Mapping[str, Any]) -> Value:
        """A cell for a file: local times without a zone, labels for codes, Yes/No."""
        value = report_cell(column, raw.get(column.key), self.zone)
        match value:
            case None:
                return None
            case bool():
                return copy.REPORTS["yes"] if value else copy.REPORTS["no"]
            case datetime():
                return value.replace(tzinfo=None)
            case str():
                if column.type is ColumnType.ENUM and column.options:
                    value = column.options.get(value, value)
                return safe_text(value)
            case _:
                return value


def _amount_rows(columns: Sequence[Column], aggregate: Aggregate) -> list[dict[str, Amount]]:
    """Subtotal or total lines: line k shows each summed column's k-th currency (or unit)."""
    width = max((len(aggregate.sums.get(c.key, [])) for c in columns if c.summable), default=0)
    lines: list[dict[str, Amount]] = []
    for k in range(max(width, 1)):
        line: dict[str, Amount] = {}
        for c in columns:
            amounts = aggregate.sums.get(c.key, []) if c.summable else []
            if k < len(amounts):
                line[c.key] = amounts[k]
        lines.append(line)
    return lines


# ---------------------------------------------------------------- writers


class _XlsxWriter:
    def __init__(
        self,
        layout: ReportLayout,
        spool: IO[bytes],
        *,
        book: Workbook | None = None,
        sheet_title: str | None = None,
    ) -> None:
        self._layout = layout
        self._spool = spool
        self._book = book if book is not None else Workbook(write_only=True)
        self._sheet = self._book.create_sheet(title=sheet_title or _sheet_title(layout.title))
        self._sheet.freeze_panes = "A2"
        for n, c in enumerate(layout.columns, start=1):
            width = max(10, min(40, len(c.title) + 4))
            self._sheet.column_dimensions[get_column_letter(n)].width = width
        self._sheet.append([self._bold(c.title) for c in layout.columns])

    def _bold(self, value: Value) -> Cell:
        out = _write_cell(self._sheet, value)
        out.font = _BOLD
        return out

    def _cell(self, column: Column, raw: Mapping[str, Any]) -> Cell:
        value = self._layout.display(column, raw)
        out = _write_cell(self._sheet, value)
        if value is None:
            return out
        match column.type:
            case ColumnType.MONEY:
                out.number_format = money_format(self._layout.dim_of(column, raw))
            case ColumnType.QUANTITY:
                assert isinstance(value, Decimal)
                out.number_format = quantity_format(value, self._layout.dim_of(column, raw))
            case ColumnType.RATE:
                out.number_format = "0.00######"
            case ColumnType.PERCENT:
                out.number_format = "0.00"
            case ColumnType.INTEGER:
                out.number_format = "0"
            case ColumnType.DATE:
                out.number_format = _DATE
            case ColumnType.DATETIME:
                out.number_format = _DATETIME
            case _:
                pass
        return out

    def group(self, label: str) -> None:
        self._sheet.append([self._bold(safe_text(label))])

    def rows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for raw in rows:
            self._sheet.append([self._cell(c, raw) for c in self._layout.columns])

    def amounts(self, label: str, aggregate: Aggregate) -> None:
        for k, line in enumerate(_amount_rows(self._layout.columns, aggregate)):
            out: list[Cell] = []
            for n, c in enumerate(self._layout.columns):
                amount = line.get(c.key)
                if n == 0 and amount is None:
                    text = f"{label} ({aggregate.count})" if k == 0 else ""
                    out.append(self._bold(safe_text(text)))
                    continue
                if amount is None or amount.value is None:
                    out.append(self._bold(None))
                    continue
                target = self._bold(amount.value)
                if c.type is ColumnType.MONEY:
                    target.number_format = money_format(amount.dim)
                elif c.type is ColumnType.QUANTITY:
                    target.number_format = quantity_format(amount.value, amount.dim)
                out.append(target)
            self._sheet.append(out)

    def finish(self) -> None:
        _write_about(self._book, self._layout.about)
        self._book.save(self._spool)


def _write_about(book: Workbook, lines: Sequence[tuple[str, str]]) -> None:
    """The closing "About" sheet: bold labels in column A, values in column B."""
    about = book.create_sheet(title=copy.REPORTS["about_sheet"])
    about.column_dimensions["A"].width = 26
    about.column_dimensions["B"].width = 80
    for label, value in lines:
        bold: Cell = _write_cell(about, safe_text(label))
        bold.font = _BOLD
        about.append([bold, safe_text(value)])


def _sheet_title(title: str) -> str:
    cleaned = "".join(ch for ch in title if ch not in "[]:*?/\\")
    return cleaned[:31] or "Report"


class _CsvWriter:
    def __init__(self, layout: ReportLayout, spool: IO[bytes]) -> None:
        self._layout = layout
        self._text = io.TextIOWrapper(spool, encoding="utf-8-sig", newline="")
        self._csv = csv.writer(self._text)
        self._group = ""
        # The leading group label replaces its selected column, never an unrelated
        # column with a similar title. Date groups may have no matching column.
        group = layout.group
        self._columns = [
            c
            for c in layout.columns
            if group is None or c.key != group.label_column or c.title != group.title
        ]
        headers = [c.title for c in self._columns]
        if layout.group is not None:
            headers.insert(0, layout.group.title)
        self._csv.writerow(headers)

    @staticmethod
    def _text_of(value: Value, column: Column, layout: ReportLayout) -> str:
        if value is None:
            return ""
        if isinstance(value, Decimal):
            return format(value, "f")
        if isinstance(value, datetime):
            return value.isoformat(sep=" ", timespec="minutes")
        if isinstance(value, date):
            return value.isoformat()
        return str(value)

    def group(self, label: str) -> None:
        self._group = safe_text(label)

    def rows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for raw in rows:
            line = [
                self._text_of(self._layout.display(c, raw), c, self._layout) for c in self._columns
            ]
            if self._layout.group is not None:
                line.insert(0, self._group)
            self._csv.writerow(line)

    def amounts(self, label: str, aggregate: Aggregate) -> None:
        """CSV carries rows only: totals belong to the XLSX and PDF."""

    def finish(self) -> None:
        self._text.flush()
        self._text.detach()


@dataclass
class _PdfWriter:
    layout: ReportLayout
    body: list[dict[str, Any]] = field(default_factory=list)

    def _row_text(self, column: Column, raw: Mapping[str, Any]) -> str:
        value = self.layout.display(column, raw)
        if value is None:
            return ""
        if column.type is ColumnType.MONEY and isinstance(value, Decimal):
            return money_text(value, self.layout.dim_of(column, raw))
        if column.type is ColumnType.QUANTITY and isinstance(value, Decimal):
            return quantity_text(value, self.layout.dim_of(column, raw))
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M")
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str) and value.startswith("'"):
            return value[1:]
        return str(value)

    def group(self, label: str) -> None:
        self.body.append({"kind": "group", "label": label, "cells": []})

    def rows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for raw in rows:
            cells = [self._row_text(c, raw) for c in self.layout.columns]
            self.body.append({"kind": "row", "label": "", "cells": cells})

    def amounts(self, label: str, aggregate: Aggregate, *, kind: str = "subtotal") -> None:
        for k, line in enumerate(_amount_rows(self.layout.columns, aggregate)):
            cells = []
            for n, c in enumerate(self.layout.columns):
                amount = line.get(c.key)
                if n == 0 and amount is None:
                    cells.append(f"{label} ({aggregate.count})" if k == 0 else "")
                elif amount is None or amount.value is None:
                    cells.append("")
                elif c.type is ColumnType.MONEY:
                    cells.append(money_text(amount.value, amount.dim))
                elif c.type is ColumnType.QUANTITY:
                    cells.append(quantity_text(amount.value, amount.dim))
                else:
                    cells.append(f"{amount.value:,}")
            self.body.append({"kind": kind, "label": "", "cells": cells})

    def html(self) -> str:
        view = {
            "title": self.layout.title,
            "meta": list(self.layout.meta_line),
            "headers": [
                {"label": c.title, "numeric": c.type in _NUMERIC} for c in self.layout.columns
            ],
            "body": self.body,
            "notes": list(self.layout.notes),
        }
        return render(_template(), view)


@cache
def _template() -> str:
    return resources.files("app.services.reports").joinpath("report.html.j2").read_text("utf-8")


# ---------------------------------------------------------------- the file


class ReportFileBuilder:
    """Feeds rows in order; writes group headings and subtotals as groups change."""

    def __init__(
        self,
        fmt: ExportFormat,
        layout: ReportLayout,
        spool: IO[bytes],
        *,
        group_totals: Mapping[object, Aggregate],
        group_labels: Mapping[object, str],
    ) -> None:
        self._fmt = fmt
        self._layout = layout
        self._spool = spool
        self._group_totals = group_totals
        self._group_labels = group_labels
        self._current: object = _NO_GROUP
        self.rows_written = 0
        self._writer: _XlsxWriter | _CsvWriter | _PdfWriter
        match fmt:
            case ExportFormat.XLSX:
                self._writer = _XlsxWriter(layout, spool)
            case ExportFormat.CSV:
                self._writer = _CsvWriter(layout, spool)
            case ExportFormat.PDF:
                self._writer = _PdfWriter(layout)

    def _label(self, key: object) -> str:
        return self._group_labels.get(key) or copy.REPORTS["none"]

    def _close_group(self) -> None:
        if self._current is _NO_GROUP:
            return
        aggregate = self._group_totals.get(self._current)
        if aggregate is not None:
            self._writer.amounts(copy.REPORTS["subtotal"], aggregate)

    def add(self, rows: Sequence[Mapping[str, Any]]) -> None:
        group = self._layout.group
        if group is None:
            self._writer.rows(rows)
            self.rows_written += len(rows)
            return
        start = 0
        for n, raw in enumerate(rows):
            key = raw.get(group.column)
            if key != self._current:
                self._writer.rows(rows[start:n])
                self._close_group()
                self._current = key
                self._writer.group(self._label(key))
                start = n
        self._writer.rows(rows[start:])
        self.rows_written += len(rows)

    async def finish(self, total: Aggregate, pdf: PdfRenderer | None) -> RenderedFile:
        if self._layout.group is not None:
            self._close_group()
        if isinstance(self._writer, _PdfWriter):
            self._writer.amounts(copy.REPORTS["total"], total, kind="total")
            if pdf is None:  # pragma: no cover - wiring error
                raise RuntimeError("a PDF renderer is needed for PDF reports")
            return await pdf.render(self._writer.html())
        self._writer.amounts(copy.REPORTS["total"], total)
        self._writer.finish()
        self._spool.seek(0)
        data = self._spool.read()
        if self._fmt is ExportFormat.CSV:
            return RenderedFile(data=data, mime_type="text/csv", extension=".csv")
        return RenderedFile(
            data=data,
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            extension=".xlsx",
        )


_NO_GROUP = object()


# --- #892 dashboard files
_SHEET_MAX = 31
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _unique_sheet_name(title: str, taken: set[str]) -> str:
    """`_sheet_title` rules, unique case-insensitively among `taken` (lower-cased names, which
    this adds to): a clash becomes ` (2)`, ` (3)`... with the base cut to keep 31 characters."""
    base = _sheet_title(title)
    name, n = base, 1
    while name.lower() in taken:
        n += 1
        suffix = f" ({n})"
        name = base[: _SHEET_MAX - len(suffix)] + suffix
    taken.add(name.lower())
    return name


def sheet_names(titles: Sequence[str], reserved: str) -> list[str]:
    """One worksheet name per title: no `[]:*?/\\`, at most 31 characters, `Report` when empty,
    unique case-insensitively and never `reserved` (the About sheet's name)."""
    taken = {reserved.lower()}
    return [_unique_sheet_name(t, taken) for t in titles]


@dataclass(frozen=True)
class DashboardSection:
    """One widget's table: its title (unsanitised), layout, group subtotals and report total."""

    title: str
    layout: ReportLayout
    group_totals: Mapping[object, Aggregate]
    group_labels: Mapping[object, str]
    total: Aggregate


class SectionWriter:
    """Feeds one section's rows in report order (as `ReportFileBuilder.add`); `close` writes the
    last subtotal and the total."""

    def __init__(self, section: DashboardSection, writer: _XlsxWriter | _PdfWriter) -> None:
        self.section = section
        self.writer = writer
        self.rows_written = 0
        self._current: object = _NO_GROUP
        self._closed = False

    def _close_group(self) -> None:
        if self._current is _NO_GROUP:
            return
        aggregate = self.section.group_totals.get(self._current)
        if aggregate is not None:
            self.writer.amounts(copy.REPORTS["subtotal"], aggregate)

    def add(self, rows: Sequence[Mapping[str, Any]]) -> None:
        group = self.section.layout.group
        if group is None:
            self.writer.rows(rows)
            self.rows_written += len(rows)
            return
        start = 0
        for n, raw in enumerate(rows):
            key = raw.get(group.column)
            if key != self._current:
                self.writer.rows(rows[start:n])
                self._close_group()
                self._current = key
                label = self.section.group_labels.get(key) or copy.REPORTS["none"]
                self.writer.group(label)
                start = n
        self.writer.rows(rows[start:])
        self.rows_written += len(rows)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.section.layout.group is not None:
            self._close_group()
        if isinstance(self.writer, _PdfWriter):
            self.writer.amounts(copy.REPORTS["total"], self.section.total, kind="total")
        else:
            self.writer.amounts(copy.REPORTS["total"], self.section.total)

    def pdf_view(self) -> dict[str, Any]:
        writer = self.writer
        assert isinstance(writer, _PdfWriter)
        return {
            "title": self.section.title or self.section.layout.title,
            "headers": [
                {"label": c.title, "numeric": c.type in _NUMERIC} for c in writer.layout.columns
            ],
            "body": writer.body,
            "notes": list(writer.layout.notes),
        }


class DashboardFileBuilder:
    """One XLSX sheet or PDF section per section, in order; one About sheet or notes block."""

    def __init__(
        self,
        fmt: ExportFormat,
        spool: IO[bytes],
        *,
        title: str,
        about: Sequence[tuple[str, str]],
        not_included: Sequence[tuple[str, str]],
    ) -> None:
        if fmt not in (ExportFormat.XLSX, ExportFormat.PDF):
            raise ValueError("a dashboard file is XLSX or PDF")
        self._fmt = fmt
        self._spool = spool
        self._title = title
        self._about = list(about)
        self._not_included = list(not_included)
        self._book: Workbook | None = (
            Workbook(write_only=True) if fmt is ExportFormat.XLSX else None
        )
        self._taken = {copy.REPORTS["about_sheet"].lower()}
        self._sections: list[SectionWriter] = []
        self._open: SectionWriter | None = None

    @property
    def rows_written(self) -> int:
        return sum(s.rows_written for s in self._sections)

    def section(self, section: DashboardSection) -> SectionWriter:
        if self._open is not None:
            self._open.close()
        writer: _XlsxWriter | _PdfWriter
        if self._book is not None:
            name = _unique_sheet_name(section.title, self._taken)
            writer = _XlsxWriter(section.layout, self._spool, book=self._book, sheet_title=name)
        else:
            writer = _PdfWriter(section.layout)
        self._open = SectionWriter(section, writer)
        self._sections.append(self._open)
        return self._open

    async def finish(self, pdf: PdfRenderer | None) -> RenderedFile:
        if self._open is not None:
            self._open.close()
        labelled = [
            (REPORT_SCHEDULE_DASHBOARDS["about_not_included"], f"{t}: {reason}")
            for t, reason in self._not_included
        ]
        if self._book is None:
            if pdf is None:  # pragma: no cover - wiring error
                raise RuntimeError("a PDF renderer is needed for PDF dashboards")
            view = {
                "title": self._title,
                "meta": [f"{label}: {value}" for label, value in self._about],
                "sections": [s.pdf_view() for s in self._sections],
                "not_included_label": REPORT_SCHEDULE_DASHBOARDS["about_not_included"],
                "not_included": [value for _, value in labelled],
            }
            return await pdf.render(render(_dashboard_template(), view))
        _write_about(self._book, [*self._about, *labelled])
        self._book.save(self._spool)
        self._spool.seek(0)
        return RenderedFile(data=self._spool.read(), mime_type=_XLSX_MIME, extension=".xlsx")


@cache
def _dashboard_template() -> str:
    return resources.files("app.services.reports").joinpath("dashboard.html.j2").read_text("utf-8")
