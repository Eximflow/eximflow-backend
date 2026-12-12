"""India: GSTR-1 Table 6A read from the offline tool's Excel workbook (#882). The rows are given as
the core's cell texts; synthetic data only (GSTINs from `gstr1_samples.py`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import pytest

from app.packs.in_.gstr1 import IN_GSTR1, MAX_LINES
from app.packs.in_.gstr1_workbook import parse_gstr1_workbook
from app.packs.registry import get_pack
from app.packs.tax_returns import TaxReturnFormatError, TaxReturnHeader
from tests.packs.gstr1_samples import GSTIN
from tests.packs.test_tax_return_kinds import kind

HEADER = TaxReturnHeader(tax_id=GSTIN, period="2026-11")
COLUMNS = [
    "Export Type",
    "Invoice Number",
    "Invoice date",
    "Invoice Value",
    "Port Code",
    "Shipping Bill Number",
    "Shipping Bill Date",
    "Rate",
    "Taxable Value",
    "Cess Amount",
]
SUMMARY: list[list[str | None]] = [
    ["Summary For EXP(6)", None, None, None, None, None, None, None, None, "HELP"],
    [None, "No. of Invoices", None, "Total Invoice Value", None, "No. of Shipping Bill"],
    [None, "2", None, "1470000", None, "2", None, None, None, "1400000"],
]
EXAMPLE: list[list[str | None]] = [
    [
        "WPAY",
        "EXP/26-27/041",
        "05-Nov-2026",
        "1050000",
        "INMUN1",
        "7801234",
        "07-Nov-2026",
        "18",
        "1000000",
        "0",
    ],
    [
        "WPAY",
        "EXP/26-27/044",
        "2026-11-18",
        "420000",
        "innsa1",
        "7809999",
        "20-11-2026",
        "18",
        "300000",
        "0",
    ],
    [
        "WPAY",
        "EXP/26-27/044",
        "2026-11-18",
        "420000",
        "innsa1",
        "7809999",
        "20-11-2026",
        "12",
        "100000",
        "25.5",
    ],
]


def parse(rows: Sequence[Sequence[str | None]]) -> list[dict[str, object]]:
    parsed = parse_gstr1_workbook(rows, HEADER)
    assert parsed.header is HEADER
    return [
        {
            "no": ln.line_no,
            "paid": ln.tax_paid,
            "inv": ln.invoice_number,
            "idt": ln.invoice_date,
            "val": ln.invoice_value,
            "port": ln.port_code,
            "sb": ln.declaration_number,
            "sbdt": ln.declaration_date,
            "taxable": ln.taxable_value,
            "tax": ln.tax_amount,
            "cess": ln.cess_amount,
        }
        for ln in parsed.lines
    ]


def test_rows_become_table_6a_lines() -> None:
    lines = parse([*SUMMARY, COLUMNS, *EXAMPLE])
    assert lines == [
        {
            "no": 1,
            "paid": True,
            "inv": "EXP/26-27/041",
            "idt": date(2026, 11, 5),
            "val": Decimal("1050000"),
            "port": "INMUN1",
            "sb": "7801234",
            "sbdt": date(2026, 11, 7),
            "taxable": Decimal("1000000"),
            "tax": Decimal("180000.00"),
            "cess": Decimal("0"),
        },
        {
            "no": 2,
            "paid": True,
            "inv": "EXP/26-27/044",
            "idt": date(2026, 11, 18),
            "val": Decimal("420000"),
            "port": "INNSA1",
            "sb": "7809999",
            "sbdt": date(2026, 11, 20),
            "taxable": Decimal("400000"),
            "tax": Decimal("66000.00"),  # 54000 + 12000
            "cess": Decimal("25.5"),
        },
    ]
    # The ticket's IGST example, rounding per row, and the other date forms.
    rows = [
        COLUMNS,
        [
            "WPAY",
            "A/1",
            "24-may-2026",
            "1",
            "INNSA1",
            "7800001",
            "05/11/2026",
            "18",
            "100000",
            None,
        ],
        ["WPAY", "A/1", "24-may-2026", "1", "INNSA1", "7800001", "05/11/2026", "12", "50000", None],
        ["WPAY", "A/2", "31-02-2026", None, None, None, "Nov 5 2026", "5", "0.10", None],
        ["WOPAY", "A/3", "2026-11-30", "99", None, "7800002", None, "0", "500", None],
        ["WOPAY", "A/4", None, "99", None, None, None, None, "500", None],
        ["WPAY", "A/5", None, "99", None, None, None, None, "500", None],
    ]
    got = parse(rows)
    assert got[0]["tax"] == Decimal("24000.00")
    assert (got[0]["idt"], got[0]["sbdt"], got[0]["cess"]) == (
        date(2026, 5, 24),
        date(2026, 11, 5),
        None,
    )
    assert got[1]["tax"] == Decimal("0.01")  # 0.005 rounds half up
    assert (got[1]["idt"], got[1]["sbdt"], got[1]["sb"], got[1]["port"]) == (None,) * 4
    assert [(g["paid"], g["tax"]) for g in got[2:]] == [
        (False, Decimal("0.00")),
        (False, Decimal("0.00")),
        (True, None),  # WPAY without a rate: IGST unknown, never guessed
    ]
    assert got[2]["idt"] == date(2026, 11, 30)


def test_header_found_by_text_not_position() -> None:
    shuffled = [
        " taxable  VALUE ",
        "Rate",
        "invoice number",
        "EXPORT TYPE",
        "Applicable % of Tax Rate",
    ]
    rows: list[list[str | None]] = [
        [None],
        shuffled,
        ["300000", "18", "EXP/1", "wpay", "65%"],
        [None, None, None, None, None],  # blank rows are skipped
        ["100000", "12", "EXP/1", "WPAY", None],
        ["5", "0", "EXP/1", "WOPAY", None],  # another export type: another line
    ]
    lines = parse(rows)
    assert [(ln["inv"], ln["paid"], ln["taxable"], ln["tax"]) for ln in lines] == [
        ("EXP/1", True, Decimal("400000"), Decimal("66000.00")),
        ("EXP/1", False, Decimal("5"), Decimal("0.00")),
    ]
    assert (lines[0]["idt"], lines[0]["port"]) == (None, None)
    # Header in row 1, no data rows: no exports.
    assert parse([COLUMNS]) == []
    # The same invoice number on two dates is two lines.
    two = parse(
        [
            COLUMNS,
            ["WPAY", "X/9", "01-Nov-2026", None, None, None, None, "18", "10", None],
            ["WPAY", "X/9", "02-Nov-2026", None, None, None, None, "18", "10", None],
        ]
    )
    assert [(ln["inv"], ln["idt"]) for ln in two] == [
        ("X/9", date(2026, 11, 1)),
        ("X/9", date(2026, 11, 2)),
    ]
    # A header below the first ten rows isn't looked for.
    with pytest.raises(TaxReturnFormatError) as err:
        parse([*([[None]] * 10), COLUMNS])
    assert err.value.code == "not_gstr1_workbook"


def _code(rows: Sequence[Sequence[str | None]]) -> str:
    with pytest.raises(TaxReturnFormatError) as err:
        parse_gstr1_workbook(rows, HEADER)
    return err.value.code


def test_refusals() -> None:
    def row(**kw: str | None) -> list[str | None]:
        values = dict(zip(COLUMNS, EXAMPLE[0], strict=True))
        values.update({k.replace("_", " "): v for k, v in kw.items()})
        return [values[c] for c in COLUMNS]

    assert _code([]) == "not_gstr1_workbook"
    assert _code([*SUMMARY, *EXAMPLE]) == "not_gstr1_workbook"  # no header row
    for missing in ("Export Type", "Invoice Number", "Taxable Value"):
        assert _code([[c for c in COLUMNS if c != missing], *EXAMPLE]) == "not_gstr1_workbook"
    assert _code([COLUMNS, row(**{"Export Type": "SEZWP"})]) == "bad_export_type"
    assert _code([COLUMNS, row(**{"Export Type": None})]) == "bad_export_type"
    assert _code([COLUMNS, row(**{"Invoice Number": None})]) == "bad_invoice"
    assert _code([COLUMNS, row(**{"Invoice Number": "X" * 65})]) == "bad_value"
    for amount in ("-1", "NaN", "1e14", "abc"):
        assert _code([COLUMNS, row(**{"Taxable Value": amount})]) == "bad_amount", amount
    assert _code([COLUMNS, row(**{"Invoice Value": "-0.01"})]) == "bad_amount"
    assert _code([COLUMNS, row(Rate="eighteen")]) == "bad_amount"
    # A rate outside 0-100 %, and a sum over the invoice's rate rows that overflows NUMERIC(18,4).
    for rate in ("100.01", "180", "-1", "-0.5%"):
        assert _code([COLUMNS, row(Rate=rate)]) == "bad_amount", rate
    assert parse([COLUMNS, row(Rate="100%")])[0]["tax"] == Decimal("1000000.00")
    big = "90000000000000"  # 9 x 10^13: each fits, the sum doesn't
    assert _code([COLUMNS, row(**{"Taxable Value": big}), row(**{"Taxable Value": big})]) == (
        "bad_amount"
    )
    assert _code([COLUMNS, row(**{"Cess Amount": big}), row(**{"Cess Amount": big})]) == (
        "bad_amount"
    )
    # IGST derived per row past 10^14: 99,999,999,999,999 @ 100 % twice.
    huge = "99999999999999"
    assert _code([COLUMNS, row(**{"Taxable Value": huge}, Rate="100"), row(Rate="100")]) == (
        "bad_amount"
    )
    # An unknown date text is unknown, not refused.
    [line] = parse([COLUMNS, row(**{"Invoice date": "5th November"})])
    assert line["idt"] is None
    many = [COLUMNS] + [row(**{"Invoice Number": f"E/{i}"}) for i in range(MAX_LINES + 1)]
    assert _code(many) == "too_many_lines"
    assert len(parse(many[:-1])) == MAX_LINES
    # Rate rows of one invoice don't count as invoices.
    rates = [COLUMNS] + [row(Rate=str(r % 28)) for r in range(MAX_LINES + 5)]
    assert len(parse(rates)) == 1


def test_wopay_pays_no_igst_whatever_its_rate() -> None:
    rows = [COLUMNS, ["WOPAY", "L/1", "05-Nov-2026", "100", None, None, None, "18", "1000", None]]
    [line] = parse(rows)
    assert (line["paid"], line["taxable"], line["tax"]) == (False, Decimal("1000"), Decimal("0.00"))


def test_unknown_columns_warn() -> None:
    rows = [[*COLUMNS, "Applicable % of Tax Rate", None, "  Remarks  "], [*EXAMPLE[0], "65%"]]
    parsed = parse_gstr1_workbook(rows, HEADER)
    assert len(parsed.lines) == 1
    assert parsed.lines[0].tax_amount == Decimal("180000.00")  # the 65 % column is not read
    assert parsed.warnings == (
        "the exp worksheet's column 'Applicable % of Tax Rate' isn't read",
        "the exp worksheet's column 'Remarks' isn't read",
    )
    assert parse_gstr1_workbook([COLUMNS, *EXAMPLE], HEADER).warnings == ()


def test_kind_declares_the_workbook() -> None:
    gstr1 = get_pack("IN").tax_return_kind("IN_GSTR1")
    assert gstr1 is IN_GSTR1
    assert gstr1.workbook_sheet == "exp"
    assert gstr1.parse_workbook is parse_gstr1_workbook
    assert "Excel workbook" in (gstr1.provenance.verify or "")
    assert "https://www.gst.gov.in/download/returns" in gstr1.provenance.sources
    assert (kind().workbook_sheet, kind().parse_workbook) == (None, None)
    with pytest.raises(ValueError, match="declared together"):
        kind(workbook_sheet="exp")
    with pytest.raises(ValueError, match="declared together"):
        kind(parse_workbook=parse_gstr1_workbook)
    with pytest.raises(ValueError, match="trimmed"):
        kind(workbook_sheet=" exp", parse_workbook=parse_gstr1_workbook)
    with pytest.raises(ValueError, match="at most 31"):
        kind(workbook_sheet="x" * 32, parse_workbook=parse_gstr1_workbook)
    assert kind(workbook_sheet="x" * 31, parse_workbook=parse_gstr1_workbook).workbook_sheet
