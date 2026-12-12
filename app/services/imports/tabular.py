"""Read an uploaded .xlsx or .csv into headers + rows of strings, with size and shape limits."""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

XLSX_MAGIC = b"PK\x03\x04"
MAX_CELL_CHARS = 2000


class TabularError(ValueError):
    """A file we won't import. `code` is a key in `copy.IMPORTS`; `params` fill its template."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


@dataclass(frozen=True, slots=True)
class DataRow:
    number: int  # spreadsheet row number (1-based, header included)
    cells: tuple[str | None, ...]


@dataclass(frozen=True, slots=True)
class Table:
    headers: tuple[str, ...]
    rows: tuple[DataRow, ...]

    def column(self, index: int) -> list[str]:
        return [c for r in self.rows if index < len(r.cells) and (c := r.cells[index])]


def cell_text(value: object) -> str | None:
    """A cell as text: integers without '.0', dates as ISO, blanks as None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        text = str(int(value)) if value.is_integer() else repr(value)
    elif isinstance(value, datetime):
        text = value.date().isoformat() if value.time() == time(0) else value.isoformat()
    elif isinstance(value, date):
        text = value.isoformat()
    elif isinstance(value, Decimal):
        text = format(value, "f")
    else:
        text = str(value)
    text = text.strip()
    return text[:MAX_CELL_CHARS] if text else None


def _shape(raw_rows: list[list[str | None]], *, max_rows: int, max_columns: int) -> Table:
    rows = [r for r in raw_rows]
    header_at = next((i for i, r in enumerate(rows) if any(c for c in r)), None)
    if header_at is None:
        raise TabularError("empty")
    header_cells = rows[header_at]
    width = max((i + 1 for i, c in enumerate(header_cells) if c), default=0)
    if width > max_columns:
        raise TabularError("too_many_columns", limit=max_columns)
    headers = tuple(
        (header_cells[i] if i < len(header_cells) else None) or f"Column {i + 1}"
        for i in range(width)
    )
    data: list[DataRow] = []
    for offset, row in enumerate(rows[header_at + 1 :], start=header_at + 2):
        cells = tuple((row[i] if i < len(row) else None) for i in range(width))
        if not any(cells):
            continue
        data.append(DataRow(offset, cells))
        if len(data) > max_rows:
            raise TabularError("too_many_rows", limit=max_rows)
    if not data:
        raise TabularError("empty")
    return Table(headers, tuple(data))


def _read_xlsx(data: bytes, *, max_rows: int, max_columns: int) -> Table:
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise TabularError("unreadable") from exc
    try:
        sheet = workbook.worksheets[0]
        raw: list[list[str | None]] = []
        # +2: the header row, and one more to detect "too many rows".
        for row in sheet.iter_rows(values_only=True):
            raw.append([cell_text(v) for v in row[: max_columns + 1]])
            if len(raw) > max_rows + 50:
                break
    finally:
        workbook.close()
    return _shape(raw, max_rows=max_rows, max_columns=max_columns)


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding == "utf-16" and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
            continue
        return text
    return data.decode("cp1252", errors="replace")


def _read_csv(data: bytes, *, max_rows: int, max_columns: int) -> Table:
    text = _decode(data)
    sample = text[:20_000]
    try:
        dialect: type[csv.Dialect] | csv.Dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    raw: list[list[str | None]] = []
    try:
        for row in csv.reader(io.StringIO(text), dialect):
            raw.append([cell_text(v) for v in row[: max_columns + 1]])
            if len(raw) > max_rows + 50:
                break
    except csv.Error as exc:
        raise TabularError("unreadable") from exc
    return _shape(raw, max_rows=max_rows, max_columns=max_columns)


def read_table(
    filename: str, data: bytes, *, max_bytes: int, max_rows: int, max_columns: int
) -> Table:
    if len(data) > max_bytes:
        raise TabularError("too_large", limit_mb=max_bytes // (1024 * 1024))
    if not data:
        raise TabularError("empty")
    name = filename.lower()
    if name.endswith(".xlsx"):
        if not data.startswith(XLSX_MAGIC):
            raise TabularError("unreadable")
        return _read_xlsx(data, max_rows=max_rows, max_columns=max_columns)
    if name.endswith((".csv", ".txt", ".tsv")):
        if data.startswith(XLSX_MAGIC):
            raise TabularError("unsupported_type")
        return _read_csv(data, max_rows=max_rows, max_columns=max_columns)
    # .xls (binary), .xlsm (macros) and anything else are refused.
    raise TabularError("unsupported_type")


# --- #882 one worksheet by name (the GSTR-1 offline tool's `exp`)
# Rows scanned at most, blank ones included: a real template pre-formats ~20,000 empty rows.
SCAN_ROWS_MAX = 100_000
# A zip bomb guard, checked on the zip's directory before anything is unpacked. The official
# GSTR-1 template unpacks to ~55 MiB in 129 parts.
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
MAX_ZIP_MEMBERS = 2000


def _check_unpacked(data: bytes, max_unpacked_bytes: int) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise TabularError("unreadable") from exc
    if len(members) > MAX_ZIP_MEMBERS or sum(m.file_size for m in members) > max_unpacked_bytes:
        raise TabularError("unpacked_too_large", limit=max_unpacked_bytes)


def read_sheet_rows(
    data: bytes,
    sheet: str,
    *,
    max_rows: int,
    max_columns: int,
    max_unpacked_bytes: int = MAX_UNPACKED_BYTES,
) -> list[list[str | None]] | None:
    """The cell texts (`cell_text`) of the worksheet named `sheet` (case-insensitive, trimmed), top to
    bottom, at most `max_rows` rows of `max_columns` cells; None when the workbook has no such sheet.
    Raises TabularError("unreadable") for a file openpyxl can't open, ("too_many_rows") past the cap,
    ("unpacked_too_large") when the zip declares more than `max_unpacked_bytes` or
    `MAX_ZIP_MEMBERS` parts.

    Blank rows don't count towards the cap; trailing blank rows are dropped."""
    from openpyxl import load_workbook

    _check_unpacked(data, max_unpacked_bytes)
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except Exception as exc:  # corrupt zip, not a workbook, malformed XML: never a 500
        raise TabularError("unreadable") from exc
    try:
        wanted = sheet.strip().casefold()
        name = next((n for n in workbook.sheetnames if n.strip().casefold() == wanted), None)
        if name is None:
            return None
        raw: list[list[str | None]] = []
        filled = 0
        try:
            for scanned, row in enumerate(
                workbook[name].iter_rows(max_col=max_columns, values_only=True), start=1
            ):
                if scanned > SCAN_ROWS_MAX:
                    raise TabularError("too_many_rows", limit=max_rows)
                cells = [cell_text(v) for v in row[:max_columns]]
                raw.append(cells)
                if any(c is not None for c in cells):
                    filled += 1
                    if filled > max_rows:
                        raise TabularError("too_many_rows", limit=max_rows)
        except TabularError:
            raise
        except Exception as exc:  # a malformed sheet part read lazily in read-only mode
            raise TabularError("unreadable") from exc
    finally:
        workbook.close()
    while raw and not any(c is not None for c in raw[-1]):
        raw.pop()
    return raw
