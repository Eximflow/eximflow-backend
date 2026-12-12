"""India: GSTR-1 Table 6A (exports) read from the GST returns offline tool's Excel workbook (#882).

The core reads the worksheet named in `IN_GSTR1.workbook_sheet` ("exp") as cell texts; this
module turns its rows into the same export lines as the JSON (`app/packs/in_/gstr1.py`).

Sources read 2026-12-12 (official only):

- [W1] https://www.gst.gov.in/download/returns (GST portal, Downloads > Offline Tools > Returns
  Offline Tool, V3.2.4): the tool is downloaded as `gst_offline_tool.zip` from
  tutorial.gst.gov.in/offlineutilities/returns/ and bundles "GSTR-1 and GSTR-2 Excel workbook
  template", section-wise CSV files and the user manual; it publishes the zip's SHA-256.
- [W2] https://tutorial.gst.gov.in/offlineutilities/returns/gst_offline_tool.zip (downloaded
  2026-12-12; SHA-256
  f0a7d6f66bf71b30e9ecd045a664dda428c8fac239f51127d656e6faac60e312, the value [W1] publishes),
  file `GSTR1_Excel_Workbook_Template_V2.2.xlsx` (SHA-256
  425084547928a31eab53123b9247bad9ded1ee421fbc9202d009260e5d9b18e5; 7,027,516 bytes): the worksheet `exp` opens with a summary block
  ("Summary For EXP(6)", then "No. of Invoices", "Total Invoice Value", "No. of Shipping Bill",
  "Total Taxable Value" and a row of totals) and its header row 4 is "Export Type", "Invoice
  Number", "Invoice date", "Invoice Value", "Port Code", "Shipping Bill Number", "Shipping Bill
  Date", "Rate", "Taxable Value", "Cess Amount". There is no integrated-tax column and no GSTIN
  or tax period on the sheet. Its "Help Instruction" sheet, section exp: "enter WPAY if the
  Export is with payment of tax or else enter WOPAY"; invoice date "in DD-MMM-YYYY. E.g.
  24-May-2017"; "Rate: Enter the applicable integrated tax rate"; taxable value "for each rate
  line item". The same zip's `Section_wise_CSV_files/GSTR1/exp.csv` sample repeats an invoice on
  two rows with different rates (one row per invoice and rate).

Derived, not stated on a page: TODO(verify): that the offline tool computes the integrated tax of
a row as taxable value x rate / 100 (the IGST used here; the matcher's tolerance absorbs rounding)
and that an export without payment carries no IGST whatever its rate. The help sheet also lists an
"Applicable % of Tax Rate" (65 %) column the V2.2 `exp` header doesn't have: like any other
unknown column it is accepted with a warning and not read.

Pure: rows in, lines out; no file library, database, network or clock.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from app.packs.in_.gstr1 import (
    _MAX_AMOUNT,
    BAD_AMOUNT,
    BAD_EXPORT_TYPE,
    BAD_INVOICE,
    MAX_LINES,
    TOO_MANY,
    _amount,
    _text,
)
from app.packs.tax_returns import (
    TaxReturnExportLine,
    TaxReturnFormatError,
    TaxReturnHeader,
    TaxReturnParsed,
)

OFFLINE_TOOL_PAGE: Final = "https://www.gst.gov.in/download/returns"
OFFLINE_TOOL_ZIP: Final = (
    "https://tutorial.gst.gov.in/offlineutilities/returns/gst_offline_tool.zip"
)

HEADER_SEARCH_ROWS: Final = 10  # the header is the first matching row among these
UNKNOWN_COLUMN: Final = "the exp worksheet's column {name!r} isn't read"
_RATE_MAX: Final = Decimal(100)
NOT_GSTR1_WORKBOOK: Final = (
    "its exp worksheet has no Table 6A header row (Export Type, Invoice Number, Taxable Value)"
)

# [W2] header texts, compared case-insensitively with whitespace collapsed.
EXPORT_TYPE: Final = "export type"
INVOICE_NUMBER: Final = "invoice number"
INVOICE_DATE: Final = "invoice date"
INVOICE_VALUE: Final = "invoice value"
PORT_CODE: Final = "port code"
SB_NUMBER: Final = "shipping bill number"
SB_DATE: Final = "shipping bill date"
RATE: Final = "rate"
TAXABLE_VALUE: Final = "taxable value"
CESS_AMOUNT: Final = "cess amount"
_REQUIRED: Final = (EXPORT_TYPE, INVOICE_NUMBER, TAXABLE_VALUE)
_COLUMNS: Final = (
    EXPORT_TYPE,
    INVOICE_NUMBER,
    INVOICE_DATE,
    INVOICE_VALUE,
    PORT_CODE,
    SB_NUMBER,
    SB_DATE,
    RATE,
    TAXABLE_VALUE,
    CESS_AMOUNT,
)

_WITH_PAYMENT: Final = "WPAY"
_WITHOUT_PAYMENT: Final = "WOPAY"
_CENT: Final = Decimal("0.01")
_ISO: Final = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:T[0-9:.]+)?")
_DMY: Final = re.compile(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})")
_D_MON_Y: Final = re.compile(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})")
_MONTHS: Final = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}


def _norm(cell: str | None) -> str:
    return " ".join(cell.split()).casefold() if cell else ""


def _header(rows: Sequence[Sequence[str | None]]) -> tuple[int, dict[str, int], list[str]]:
    """The header row's index, the column of each known header text (first occurrence) and the
    header texts that aren't read (an unknown column is accepted with a warning)."""
    for at, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
        texts = [_norm(c) for c in row]
        if EXPORT_TYPE in texts and INVOICE_NUMBER in texts:
            columns: dict[str, int] = {}
            unknown: list[str] = []
            for i, t in enumerate(texts):
                if t in _COLUMNS and t not in columns:
                    columns[t] = i
                elif t:
                    unknown.append(" ".join((row[i] or "").split()))
            if any(r not in columns for r in _REQUIRED):
                break
            return at, columns, unknown
    raise TaxReturnFormatError("not_gstr1_workbook", NOT_GSTR1_WORKBOOK)


def _date(value: str | None) -> date | None:
    """An Excel date cell (ISO), DD-MMM-YYYY ([W2]), DD-MM-YYYY or DD/MM/YYYY; else unknown."""
    if value is None:
        return None
    text = value.strip()
    if m := _ISO.fullmatch(text):
        year, month, day = (int(g) for g in m.groups())
    elif m := _D_MON_Y.fullmatch(text):
        found = _MONTHS.get(m.group(2).casefold())
        if found is None:
            return None
        day, month, year = int(m.group(1)), found, int(m.group(3))
    elif m := _DMY.fullmatch(text):
        day, month, year = (int(g) for g in m.groups())
    else:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _rate(value: str | None) -> Decimal | None:
    """A tax rate in per cent: 0 to 100 (a trailing "%" is allowed); else `bad_amount`."""
    text = value.strip().removesuffix("%").strip() if value is not None else None
    rate = _amount(text) if text else None
    if rate is not None and rate > _RATE_MAX:
        raise TaxReturnFormatError("bad_amount", BAD_AMOUNT)
    return rate


def _sum(values: list[Decimal | None]) -> Decimal | None:
    """The sum of the known values; a sum that doesn't fit NUMERIC(18,4) is `bad_amount`."""
    known = [v for v in values if v is not None]
    if not known:
        return None
    total = sum(known, Decimal(0))
    if total >= _MAX_AMOUNT:
        raise TaxReturnFormatError("bad_amount", BAD_AMOUNT)
    return total


class _Invoice:
    """The rows of one invoice (one per rate), in file order."""

    __slots__ = ("cess", "first", "tax", "tax_paid", "taxable")

    def __init__(self, tax_paid: bool, first: dict[str, str | None]) -> None:
        self.tax_paid = tax_paid
        self.first = first
        self.taxable: list[Decimal | None] = []
        self.tax: list[Decimal | None] = []
        self.cess: list[Decimal | None] = []


def _tax_paid(cell: str | None) -> bool:
    kind = cell.strip().upper() if cell else None
    if kind == _WITH_PAYMENT:
        return True
    if kind == _WITHOUT_PAYMENT:
        return False
    raise TaxReturnFormatError("bad_export_type", BAD_EXPORT_TYPE)


def _row_tax(tax_paid: bool, taxable: Decimal | None, rate: Decimal | None) -> Decimal | None:
    """The row's IGST, derived (see the module docstring): none without payment; unknown
    when the taxable value or the rate is blank."""
    if not tax_paid:
        return Decimal("0.00")
    if taxable is None or rate is None:
        return None
    return (taxable * rate / 100).quantize(_CENT, rounding=ROUND_HALF_UP)


def parse_gstr1_workbook(
    rows: Sequence[Sequence[str | None]], header: TaxReturnHeader
) -> TaxReturnParsed:
    """One line per export invoice of the `exp` worksheet's rows, in order of first appearance;
    the header is the one the person chose (the workbook has none)."""
    at, columns, unknown = _header(rows)

    def cell(row: Sequence[str | None], name: str) -> str | None:
        i = columns.get(name)
        value = row[i] if i is not None and i < len(row) else None
        return (value.strip() or None) if value is not None else None

    invoices: dict[tuple[bool, str, date | None], _Invoice] = {}
    for row in rows[at + 1 :]:
        if not any(c is not None and c.strip() for c in row):
            continue
        tax_paid = _tax_paid(cell(row, EXPORT_TYPE))
        number = _text(cell(row, INVOICE_NUMBER), "invoice_number")
        if number is None:
            raise TaxReturnFormatError("bad_invoice", BAD_INVOICE)
        key = (tax_paid, number, _date(cell(row, INVOICE_DATE)))
        invoice = invoices.get(key)
        if invoice is None:
            if len(invoices) >= MAX_LINES:
                raise TaxReturnFormatError("too_many_lines", TOO_MANY.format(limit=MAX_LINES))
            invoice = invoices[key] = _Invoice(tax_paid, {c: cell(row, c) for c in _COLUMNS})
        taxable = _amount(cell(row, TAXABLE_VALUE))
        invoice.taxable.append(taxable)
        invoice.tax.append(_row_tax(tax_paid, taxable, _rate(cell(row, RATE))))
        invoice.cess.append(_amount(cell(row, CESS_AMOUNT)))

    lines: list[TaxReturnExportLine] = []
    for (tax_paid, number, invoice_date), inv in invoices.items():
        first = inv.first
        port = _text(first[PORT_CODE], "port_code")
        lines.append(
            TaxReturnExportLine(
                line_no=len(lines) + 1,
                tax_paid=tax_paid,
                invoice_number=number,
                invoice_date=invoice_date,
                invoice_value=_amount(first[INVOICE_VALUE]),
                port_code=port.upper() if port else None,
                declaration_number=_text(first[SB_NUMBER], "declaration_number"),
                declaration_date=_date(first[SB_DATE]),
                taxable_value=_sum(inv.taxable),
                # Unknown when any row's IGST is unknown: a partial sum would understate it.
                tax_amount=None if None in inv.tax else _sum(inv.tax),
                cess_amount=_sum(inv.cess),
            )
        )
    return TaxReturnParsed(
        header=header,
        lines=tuple(lines),
        warnings=tuple(UNKNOWN_COLUMN.format(name=name) for name in unknown),
    )


__all__ = ["OFFLINE_TOOL_PAGE", "OFFLINE_TOOL_ZIP", "parse_gstr1_workbook"]
