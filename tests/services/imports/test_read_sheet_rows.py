"""One worksheet read by name (#882): the GSTR-1 offline tool's `exp` sheet. Workbooks are built
in memory with synthetic data."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, date, datetime

import pytest
from openpyxl import Workbook

from app.services.imports.tabular import TabularError, read_sheet_rows


def workbook(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = Workbook()
    first = wb.active
    assert first is not None
    wb.remove(first)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_reads_the_named_sheet() -> None:
    data = workbook(
        {
            "b2b": [["GSTIN/UIN of Recipient"], ["24AAACE1234F1ZC"]],
            "EXP ": [
                ["Summary For EXP(6)"],
                ["Export Type", "Invoice Number", "Invoice date", "Shipping Bill Number", "Rate"],
                [],
                [
                    "WPAY",
                    "EXP/1",
                    datetime(2026, 11, 5, tzinfo=UTC).replace(tzinfo=None),
                    7801234.0,
                    18,
                ],
                ["WOPAY", "EXP/2", date(2026, 11, 6), 7801235, 0.5, "beyond", "the cap"],
                [None, None],
                [None],
            ],
            "hsn": [["HSN"], ["8471"]],
        }
    )
    rows = read_sheet_rows(data, "exp", max_rows=4, max_columns=5)
    assert rows == [
        ["Summary For EXP(6)", None, None, None, None],
        ["Export Type", "Invoice Number", "Invoice date", "Shipping Bill Number", "Rate"],
        [None] * 5,  # an interior blank row is kept; trailing ones are dropped
        ["WPAY", "EXP/1", "2026-11-05", "7801234", "18"],  # dates ISO, whole floats without .0
        ["WOPAY", "EXP/2", "2026-11-06", "7801235", "0.5"],  # cells past the cap are cut
    ]
    assert read_sheet_rows(data, " Exp ", max_rows=4, max_columns=5) == rows
    # No such sheet.
    assert read_sheet_rows(workbook({"b2b": [["x"]]}), "exp", max_rows=4, max_columns=5) is None
    # Zip magic but not a workbook, and a truncated workbook.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("hello.txt", "not a workbook")
    for bad in (buf.getvalue(), b"PK\x03\x04" + b"\x00" * 64, data[: len(data) // 2]):
        with pytest.raises(TabularError) as err:
            read_sheet_rows(bad, "exp", max_rows=4, max_columns=5)
        assert err.value.code == "unreadable"
    # More filled rows than the cap.
    with pytest.raises(TabularError) as err:
        read_sheet_rows(data, "exp", max_rows=3, max_columns=5)
    assert err.value.code == "too_many_rows"
    # Blank rows don't count towards the cap.
    padded = workbook({"exp": [["a"], *([[None, None]] * 50), ["b"]]})
    got = read_sheet_rows(padded, "exp", max_rows=2, max_columns=2)
    assert got is not None
    assert (got[0][0], got[-1][0], len(got)) == ("a", "b", 52)
