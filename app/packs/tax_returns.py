"""Tax returns read back to check export declarations against them (#864).

Some jurisdictions pay a refund on exports only when the declaration matches what the exporter
reported in a tax return (India: the IGST refund needs the shipping bill to match GSTR-1 Table 6A).
A pack declares each return it can read as a `TaxReturnKind` (a pack fact, so it carries its
sources and whether its format has been checked on a primary source): a pure `parse` from the
file the person downloads from the tax portal to the return's export lines, and one hint per
compared field (the refund error a mismatch is likely to cause, and its fix). The core stores the
lines and matches them to its declarations; it never knows a country's format and never calls a
portal.

Pure data and functions: this module imports only `app.core` and `app.packs`' fact modules.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final

from app.packs.facts import FIELD_KEY, PackFact, _code, _text, _unique
from app.packs.gov_files import GovFileFormat

TAX_RETURN_CODE_MAX: Final = 48


class TaxReturnFormatError(ValueError):
    """The whole file isn't this kind's return (unreadable, wrong shape, too many lines)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxReturnHeader:
    tax_id: str  # the filer's tax id (IN: GSTIN), upper-cased
    period: str  # "YYYY-MM"


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxReturnExportLine:
    line_no: int  # 1-based order in the file
    tax_paid: bool  # exported with payment of tax (IN: WPAY)
    invoice_number: str
    invoice_date: date | None
    invoice_value: Decimal | None  # in the return's currency
    port_code: str | None
    declaration_number: str | None  # IN: shipping bill number
    declaration_date: date | None
    taxable_value: Decimal | None  # sum over the invoice's items
    tax_amount: Decimal | None  # IN: IGST, sum over items
    cess_amount: Decimal | None


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxReturnParsed:
    header: TaxReturnHeader
    lines: tuple[TaxReturnExportLine, ...]
    # --- #882 what the parser noticed but didn't refuse (an unknown column), pack copy
    warnings: tuple[str, ...] = ()


class TaxReturnField(StrEnum):
    DECLARATION_NUMBER = "declaration_number"
    DECLARATION_DATE = "declaration_date"
    PORT_CODE = "port_code"
    INVOICE_NUMBER = "invoice_number"
    INVOICE_DATE = "invoice_date"
    TAX_AMOUNT = "tax_amount"
    TAX_PAID = "tax_paid"


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxReturnFieldHint:
    field: TaxReturnField
    refund_error: str | None  # the authority's refund error code; None when none is confirmed
    fix: str  # plain-English fix, pack copy


type TaxReturnParse = Callable[[bytes], TaxReturnParsed]

# --- #882 offline-tool workbook
# The rows of the named worksheet as cell texts (None = blank), top to bottom, and the header the
# person chose on upload (the workbook carries neither the filer's tax id nor the period).
type TaxReturnWorkbookParse = Callable[
    [Sequence[Sequence[str | None]], TaxReturnHeader], TaxReturnParsed
]
WORKBOOK_SHEET_MAX: Final = 31  # Excel's limit on a worksheet name
# --- end #882


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxReturnKind(PackFact):
    """A tax return the pack can read, and how its export lines are checked."""

    code: str  # UPPER_SNAKE, at most 48 characters, unique per pack: "IN_GSTR1"
    name: str
    format: GovFileFormat
    tax_id_type: str  # the `CompanyRegistration.type_code` the filer's tax id is ("GSTIN")
    refund_programme: str  # the incentive programme whose claims are checked ("IGST_REFUND")
    currency: str  # the return's amounts ("INR")
    tax_tolerance: Decimal  # an absolute tax difference up to this is not a mismatch
    parse: TaxReturnParse
    hints: tuple[TaxReturnFieldHint, ...]  # one per `TaxReturnField`
    # The declaration facts (`ShippingBillRef.facts`, set by the pack's customs rules) that say
    # whether tax was paid on the export and how much; None: our records don't say.
    tax_paid_fact: str | None = None
    tax_amount_fact: str | None = None
    # --- #882 offline-tool workbook: a second format of the same return (both set or both None)
    workbook_sheet: str | None = None  # the worksheet holding the export lines ("exp")
    parse_workbook: TaxReturnWorkbookParse | None = None

    def __post_init__(self) -> None:
        PackFact.__post_init__(self)
        _code(self.code, "a tax return kind code")
        if len(self.code) > TAX_RETURN_CODE_MAX:
            raise ValueError(f"a tax return kind code is at most {TAX_RETURN_CODE_MAX} long")
        _text(self.name, "a tax return kind name")
        _code(self.tax_id_type, "a registration type")
        _code(self.refund_programme, "an incentive programme code")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise ValueError(f"a currency is an ISO 4217 code: {self.currency!r}")
        if self.tax_tolerance < 0:
            raise ValueError("a tax tolerance is not negative")
        fields = [h.field for h in self.hints]
        _unique(fields, "hint fields")
        if set(fields) != set(TaxReturnField):
            raise ValueError("a tax return kind gives one hint per compared field")
        for fact in (self.tax_paid_fact, self.tax_amount_fact):
            if fact is not None and not FIELD_KEY.fullmatch(fact):
                raise ValueError(f"a declaration fact is lower_snake: {fact!r}")
        for hint in self.hints:
            _text(hint.fix, "a fix")
            if hint.refund_error is not None:
                _code(hint.refund_error, "a refund error code")
        # --- #882 offline-tool workbook
        if (self.workbook_sheet is None) != (self.parse_workbook is None):
            raise ValueError("a workbook sheet and a workbook parser are declared together")
        if self.workbook_sheet is not None:
            _text(self.workbook_sheet, "a workbook sheet name")
            if len(self.workbook_sheet) > WORKBOOK_SHEET_MAX:
                raise ValueError(f"a workbook sheet name is at most {WORKBOOK_SHEET_MAX} long")

    def hint(self, field: TaxReturnField) -> TaxReturnFieldHint:
        return next(h for h in self.hints if h.field is field)


__all__ = [
    "TaxReturnExportLine",
    "TaxReturnField",
    "TaxReturnFieldHint",
    "TaxReturnFormatError",
    "TaxReturnHeader",
    "TaxReturnKind",
    "TaxReturnParse",
    "TaxReturnParsed",
    "TaxReturnWorkbookParse",
]
