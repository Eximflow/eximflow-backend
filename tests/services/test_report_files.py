"""Report files (ADR 0111) without a database: XLSX cells are typed with currency and unit number
formats, group headings and subtotals follow the rows, totals close the sheet, the About sheet
describes the request; CSV carries rows only; the PDF is the sandboxed HTML through the renderer."""

from __future__ import annotations

import csv
import io
import tempfile
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from app.clients.pdf.fake import HtmlOnlyRenderer
from app.core.record_constants import ExportFormat
from app.core.report_constants import ColumnType
from app.core.reports import PENDING_DOCUMENTS, Column, Group
from app.repositories.reports import Aggregate, Amount
from app.services.reports.files import (
    ReportFileBuilder,
    ReportLayout,
    money_format,
    money_text,
    quantity_format,
    quantity_text,
    safe_text,
)

ZONE = ZoneInfo("Asia/Kolkata")
COLUMNS = (
    Column("order_ref", ColumnType.REF, link_column="order_id", link_type="sales_order"),
    Column("customer", ColumnType.TEXT),
    Column("unit", ColumnType.TEXT),
    Column("balance_qty", ColumnType.QUANTITY, unit_column="unit", summable=True),
    Column("currency", ColumnType.TEXT),
    Column("balance_value", ColumnType.MONEY, currency_column="currency", summable=True),
    Column("balance_value_base", ColumnType.MONEY, base_currency=True, summable=True),
    Column("latest_ship_date", ColumnType.DATE),
    Column("etd", ColumnType.DATETIME),
    Column("days_late", ColumnType.INTEGER),
    Column("order_status", ColumnType.ENUM, options={"confirmed": "Confirmed"}),
    Column("late", ColumnType.BOOLEAN, label="Late"),
    Column("rate", ColumnType.RATE, label="Rate"),
)
GROUP = Group("customer", "customer_id", "customer")
A, B = uuid.uuid4(), uuid.uuid4()


def _row(customer: uuid.UUID, name: str, **kw: Any) -> dict[str, Any]:
    base = {
        "row_id": uuid.uuid4(),
        "order_id": uuid.uuid4(),
        "order_ref": "SO/26-27/0001",
        "customer_id": customer,
        "customer": name,
        "unit": "KGM",
        "balance_qty": Decimal("600.0000"),
        "currency": "USD",
        "balance_value": Decimal("1500.00"),
        "balance_value_base": Decimal("126000.00"),
        "latest_ship_date": date(2026, 11, 20),
        "etd": datetime(2026, 11, 30, 20, 0, tzinfo=UTC),
        "days_late": 11,
        "order_status": "confirmed",
        "late": True,
        "rate": Decimal("84.00000000"),
    }
    return {**base, **kw}


ROWS = [
    _row(A, "Alpha GmbH"),
    _row(
        A,
        "Alpha GmbH",
        currency="JPY",
        balance_value=Decimal("150000"),
        unit="TNE",
        balance_qty=Decimal("1.5000"),
        balance_value_base=None,
    ),
    _row(B, "=cmd|' /C calc'!A0", order_ref="SO/26-27/0002"),
]


def _aggregate(count: int, values: dict[str, list[Amount]]) -> Aggregate:
    return Aggregate(count=count, sums=values)


GROUP_TOTALS = {
    A: _aggregate(
        2,
        {
            "balance_qty": [Amount("KGM", Decimal("600.0000")), Amount("TNE", Decimal("1.5000"))],
            "balance_value": [Amount("JPY", Decimal("150000")), Amount("USD", Decimal("1500.00"))],
            "balance_value_base": [Amount("INR", None)],
        },
    ),
    B: _aggregate(
        1,
        {
            "balance_qty": [Amount("KGM", Decimal("600.0000"))],
            "balance_value": [Amount("USD", Decimal("1500.00"))],
            "balance_value_base": [Amount("INR", Decimal("126000.00"))],
        },
    ),
}
TOTAL = _aggregate(
    3,
    {
        "balance_qty": [Amount("KGM", Decimal("1200.0000")), Amount("TNE", Decimal("1.5000"))],
        "balance_value": [Amount("JPY", Decimal("150000")), Amount("USD", Decimal("3000.00"))],
        "balance_value_base": [Amount("INR", None)],
    },
)


def _layout(group: Group | None = GROUP) -> ReportLayout:
    return ReportLayout(
        title="Order book",
        columns=COLUMNS,
        group=group,
        base_currency="INR",
        zone=ZONE,
        about=[("Report", "Order book"), ("Filters", "Currency: USD"), ("Notes", "=1+1")],
        notes=["Base-currency figures are blank for JPY."],
        meta_line=["Synthetic Exports", "As of 2026-12-01"],
    )


async def _build(fmt: ExportFormat, group: Group | None = GROUP) -> Any:
    with tempfile.SpooledTemporaryFile() as spool:
        builder = ReportFileBuilder(
            fmt,
            _layout(group),
            spool,
            group_totals=GROUP_TOTALS,
            group_labels={A: "Alpha GmbH", B: "=cmd|' /C calc'!A0"},
        )
        builder.add(ROWS[:1])
        builder.add(ROWS[1:])
        rendered = await builder.finish(TOTAL, HtmlOnlyRenderer())
        assert builder.rows_written == 3
        return rendered


async def test_xlsx_cells_are_typed_and_grouped() -> None:
    rendered = await _build(ExportFormat.XLSX)
    assert rendered.extension == ".xlsx"
    book = load_workbook(io.BytesIO(rendered.data))
    sheet = book.worksheets[0]
    assert sheet.title == "Order book"
    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    assert rows[0][:3] == ["Order", "Customer", "Unit"]
    assert rows[1][0] == "Alpha GmbH"  # group heading
    # Row 3: the first order line.
    value = sheet.cell(row=3, column=6)
    assert (value.data_type, value.number_format) == ("n", '#,##0.00 "USD"')
    assert Decimal(str(value.value)) == Decimal("1500.00")
    assert sheet.cell(row=3, column=7).number_format == '#,##0.00 "INR"'
    assert sheet.cell(row=3, column=4).number_format == '#,##0 "KGM"'
    assert sheet.cell(row=4, column=4).number_format == '#,##0.0 "TNE"'
    # JPY has no minor unit.
    assert sheet.cell(row=4, column=6).number_format == '#,##0 "JPY"'
    assert sheet.cell(row=3, column=8).is_date
    # Times are the workspace's local time (UTC 20:00 = IST 01:30 next day).
    local = datetime(2026, 12, 1, 1, 30, tzinfo=ZONE).replace(tzinfo=None)
    assert sheet.cell(row=3, column=9).value == local
    assert sheet.cell(row=3, column=10).value == 11
    assert sheet.cell(row=3, column=11).value == "Confirmed"
    assert sheet.cell(row=3, column=12).value == "Yes"
    assert sheet.cell(row=3, column=13).number_format == "0.00######"
    # Subtotal of Alpha: one line per currency/unit, the first one labelled with the count.
    assert rows[4][0] == "Subtotal (2)"
    assert Decimal(str(rows[4][5])) == Decimal("150000")
    assert Decimal(str(rows[5][5])) == Decimal("1500.00")
    assert rows[4][6] is None  # partial base total stays blank
    assert sheet.cell(row=5, column=6).number_format == '#,##0 "JPY"'
    # A group label that looks like a formula is neutralised, as is any text cell.
    assert rows[6][0] == "'=cmd|' /C calc'!A0"
    assert rows[7][1] == "'=cmd|' /C calc'!A0"
    assert rows[8][0] == "Subtotal (1)"
    assert rows[-2][0] == "Total (3)"
    about = [list(r) for r in book["About"].iter_rows(values_only=True)]
    assert about[0] == ["Report", "Order book"]
    assert about[2] == ["Notes", "'=1+1"]


async def test_xlsx_without_grouping_has_rows_then_totals() -> None:
    rendered = await _build(ExportFormat.XLSX, group=None)
    rows = [
        list(r)
        for r in load_workbook(io.BytesIO(rendered.data)).worksheets[0].iter_rows(values_only=True)
    ]
    assert len(rows) == 1 + 3 + 2
    assert rows[4][0] == "Total (3)"


async def test_csv_rows_only_with_the_group_first() -> None:
    rendered = await _build(ExportFormat.CSV)
    assert (rendered.mime_type, rendered.extension) == ("text/csv", ".csv")
    lines = list(csv.reader(io.StringIO(rendered.data.decode("utf-8-sig"))))
    assert lines[0][:2] == ["Customer", "Order"]
    assert lines[0].count("Customer") == 1
    assert all(len(line) == len(COLUMNS) for line in lines)
    assert len(lines) == 4
    assert lines[1][0] == "Alpha GmbH"
    assert lines[1][5] == "1500.00"
    assert lines[1][7] == "2026-11-20"
    assert lines[1][8] == "2026-12-01 01:30"
    assert lines[3][0] == "'=cmd|' /C calc'!A0"


async def test_pdf_is_html_through_the_renderer() -> None:
    rendered = await _build(ExportFormat.PDF)
    assert rendered.extension == ".html"  # the HTML-only stand-in
    html = rendered.data.decode()
    assert "<h1>Order book</h1>" in html
    assert "1,500.00 USD" in html
    assert "150,000 JPY" in html
    assert "600 KGM" in html
    assert "Subtotal (2)" in html
    assert "Total (3)" in html
    assert "Synthetic Exports" in html
    assert "Base-currency figures are blank for JPY." in html
    # Text is escaped by the sandboxed renderer, never run.
    assert "=cmd|&#39; /C calc&#39;!A0" in html
    assert "<script" not in html


@pytest.mark.parametrize(
    ("currency", "expected"),
    [
        ("USD", '#,##0.00 "USD"'),
        ("JPY", '#,##0 "JPY"'),
        ("KWD", '#,##0.000 "KWD"'),
        (None, "#,##0.00"),
    ],
)
def test_money_format(currency: str | None, expected: str) -> None:
    assert money_format(currency) == expected


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (Decimal("1000.0000"), "KGM", '#,##0 "KGM"'),
        (Decimal("1.5000"), "TNE", '#,##0.0 "TNE"'),
        (Decimal("0.12345"), None, "#,##0.0000"),
        (Decimal("1E+3"), "H87", '#,##0 "H87"'),
    ],
)
def test_quantity_format(value: Decimal, unit: str | None, expected: str) -> None:
    assert quantity_format(value, unit) == expected


def test_texts() -> None:
    assert money_text(Decimal("1234.5"), "USD") == "1,234.50 USD"
    assert money_text(Decimal("1234"), None) == "1,234.00"
    assert quantity_text(Decimal("1500.0000"), "KGM") == "1,500 KGM"
    assert quantity_text(Decimal("0.5"), None) == "0.5"
    for bad in ("=1", "+1", "-1", "@x", "\tx"):
        assert safe_text(bad).startswith("'")
    assert safe_text("plain") == "plain"


@pytest.mark.parametrize("grouped", [True, False])
async def test_pending_documents_csv_has_one_shipment_column(grouped: bool) -> None:
    report = PENDING_DOCUMENTS
    group = next(g for g in report.groups if g.key == "shipment") if grouped else None
    layout = ReportLayout("Pending documents", report.columns, group, "INR", ZONE, [])
    with tempfile.SpooledTemporaryFile() as spool:
        builder = ReportFileBuilder(
            ExportFormat.CSV,
            layout,
            spool,
            group_totals={},
            group_labels={A: "EXP-01", B: "EXP-02"},
        )
        for key, ref, doc in (
            (A, "EXP-01", "Invoice"),
            (A, "EXP-01", "Packing list"),
            (B, "EXP-02", "Certificate"),
        ):
            builder.add([{"shipment_id": key, "shipment_ref": ref, "document": doc}])
        export = await builder.finish(TOTAL, None)
    header, *rows = list(csv.reader(io.StringIO(export.data.decode("utf-8-sig"))))
    assert header.count("Shipment") == 1
    assert header == [c.title for c in report.columns]
    assert all(len(row) == len(header) for row in rows)
    assert [(row[0], row[header.index("Document")]) for row in rows] == [
        ("EXP-01", "Invoice"),
        ("EXP-01", "Packing list"),
        ("EXP-02", "Certificate"),
    ]
