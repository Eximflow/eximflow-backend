"""India: GSTR-1 Table 6A (exports) read back for the IGST refund pre-check (#864).

Sources read 2026-12-11 (official only):

- [S1] https://tutorial.gst.gov.in/userguide/returns/Creation_of_Outward_Supplies_Return_in_GSTR-1.htm
  (GST portal user manual, "Form GSTR-1 > Creation and Submission of Statement of Outward
  Supplies"): Table 6A "Exports Invoices" holds per invoice the invoice number and date, the port
  code, the shipping bill / bill of export number ("minimum 3 and maximum 15 digit numeric") and
  date, the total invoice value, a "GST Payment" choice ("whether the GST is paid against the
  invoice or not") and the taxable value and tax per rate. Table 9A "Amended Exports Invoices"
  amends an export invoice "from earlier tax period" in a later return. "PREPARE OFFLINE" uploads
  "the JSON file containing invoice details".
- [S2] https://www.chennaicustoms.gov.in/wp-content/uploads/2025/08/IGST-Refund-Response.pdf
  (Chennai Customs, "IGST Refund Response/Error Codes and Rectification procedure"): SB001
  "Invalid SB details" is "a mismatch between the SB number furnished in GSTR-1/6A and the SB
  number in Customs records", rectified "by amending GSTR-1 using Form 9A"; SB003 "GSTIN
  mismatch"; SB005 "Invalid Invoice Number" arises "when the invoice number declared in the
  Invoice Table in the SB does not match the one declared in GSTR-1", corrected "using Form 9A"
  when GSTR-1 is wrong, while "if the SB itself contains the wrong invoice number, no amendment is
  possible once the EGM is filed".

Not found on an official page: the JSON key names. GSTN publishes no schema of the GSTR-1 JSON
the portal and the offline tool exchange; the keys below (`gstin`, `fp`, `exp[].exp_typ` or
`ex_tp`, `inv[].inum/idt/val/sbpcode/sbnum/sbdt/itms[].txval/rt/iamt/csamt`) follow the
orchestrator's spec. TODO(verify): the GSTR-1 JSON key names and which of `exp_typ` / `ex_tp`
the portal emits today, against a real download.

The offline tool's Excel workbook (#882) is a second format of the same return: its `exp`
worksheet is parsed by `app/packs/in_/gstr1_workbook.py` (sources there).

Not compared and left out of the hints: the GSTIN on the shipping bill (SB003; the declaration
facts don't hold it).

Pure: bytes in, lines out; no database, network or clock.
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Final

from app.packs.facts import to_verify
from app.packs.gov_files import GovFileFormat
from app.packs.tax_returns import (
    TaxReturnExportLine,
    TaxReturnField,
    TaxReturnFieldHint,
    TaxReturnFormatError,
    TaxReturnHeader,
    TaxReturnKind,
    TaxReturnParsed,
)

GSTR1_MANUAL: Final = "https://tutorial.gst.gov.in/userguide/returns/Creation_of_Outward_Supplies_Return_in_GSTR-1.htm"
IGST_REFUND_CODES: Final = (
    "https://www.chennaicustoms.gov.in/wp-content/uploads/2025/08/IGST-Refund-Response.pdf"
)

MAX_LINES: Final = 1000
# [S1] fields as the portal stores them; our columns' limits guard a hostile file.
_FP: Final = re.compile(r"(0[1-9]|1[0-2])(\d{4})")
_DATE: Final = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
_WITH_PAYMENT: Final = "WPAY"
_WITHOUT_PAYMENT: Final = "WOPAY"
_MAX_AMOUNT: Final = Decimal(10) ** 14  # NUMERIC(18,4)
_LIMITS: Final = {"invoice_number": 64, "port_code": 16, "declaration_number": 35}

NOT_JSON: Final = "the file isn't JSON"
NOT_GSTR1: Final = "the file isn't a GSTR-1 JSON downloaded from the GST portal"
BAD_EXPORT_TYPE: Final = "an export in Table 6A is neither with nor without payment of tax"
BAD_INVOICE: Final = "an export invoice in Table 6A has no invoice number"
BAD_VALUE: Final = "a value in Table 6A is too long to be the portal's"
BAD_AMOUNT: Final = "an amount in Table 6A isn't a number of zero or more"
TOO_MANY: Final = "it has more than {limit} export invoices"

_FIX_RETURN: Final = "Amend {what} in GSTR-1 Table 9A in your next return"
FIX_DECLARATION_NUMBER: Final = (
    _FIX_RETURN.format(what="the shipping bill number")
    + ", or correct the shipping bill here if ours is wrong."
)
FIX_DECLARATION_DATE: Final = (
    _FIX_RETURN.format(what="the shipping bill date")
    + ", or correct the shipping bill here if ours is wrong."
)
FIX_PORT_CODE: Final = (
    _FIX_RETURN.format(what="the port code")
    + ", or correct the shipping bill here if ours is wrong."
)
FIX_INVOICE_NUMBER: Final = (
    _FIX_RETURN.format(what="the invoice number")
    + ", or correct the invoice here if ours is wrong."
)
FIX_INVOICE_DATE: Final = (
    _FIX_RETURN.format(what="the invoice date") + ", or correct the invoice here if ours is wrong."
)
FIX_TAX_AMOUNT: Final = (
    _FIX_RETURN.format(what="the IGST amount")
    + ", or correct the IGST on the shipping bill here if ours is wrong."
)
FIX_TAX_PAID: Final = (
    "The return reports this export without payment of IGST, but the shipping bill says IGST was "
    "paid. Amend it in GSTR-1 Table 9A as an export with payment of tax in your next return."
)

HINTS: Final = (
    # [S2] SB001: the SB number in GSTR-1/6A doesn't match Customs.
    TaxReturnFieldHint(
        field=TaxReturnField.DECLARATION_NUMBER, refund_error="SB001", fix=FIX_DECLARATION_NUMBER
    ),
    # TODO(verify): the refund error a shipping bill date or port code mismatch causes; [S2]
    # names only the SB number for SB001.
    TaxReturnFieldHint(
        field=TaxReturnField.DECLARATION_DATE, refund_error=None, fix=FIX_DECLARATION_DATE
    ),
    TaxReturnFieldHint(field=TaxReturnField.PORT_CODE, refund_error=None, fix=FIX_PORT_CODE),
    # [S2] SB005: the invoice number in the SB doesn't match GSTR-1.
    TaxReturnFieldHint(
        field=TaxReturnField.INVOICE_NUMBER, refund_error="SB005", fix=FIX_INVOICE_NUMBER
    ),
    # No refund error code is published for these three on [S2].
    TaxReturnFieldHint(field=TaxReturnField.INVOICE_DATE, refund_error=None, fix=FIX_INVOICE_DATE),
    TaxReturnFieldHint(field=TaxReturnField.TAX_AMOUNT, refund_error=None, fix=FIX_TAX_AMOUNT),
    TaxReturnFieldHint(field=TaxReturnField.TAX_PAID, refund_error=None, fix=FIX_TAX_PAID),
)


def _text(value: object, what: str) -> str | None:
    """A trimmed string from a JSON string or whole number (`sbnum` may be either). A number
    that isn't a whole number of at most the field's length is `bad_value`, checked before any
    conversion: a hostile exponent (`1e1000000`) would otherwise build a huge integer."""
    if value is None or isinstance(value, bool):
        return None
    limit = _LIMITS[what]
    if isinstance(value, Decimal):
        if not value.is_finite() or value.adjusted() >= limit or value != value.to_integral_value():
            raise TaxReturnFormatError("bad_value", BAD_VALUE)
        value = int(value)
    if not isinstance(value, int | str):
        raise TaxReturnFormatError("bad_value", BAD_VALUE)
    text = str(value).strip()
    if not text:
        return None
    if len(text) > limit:
        raise TaxReturnFormatError("bad_value", BAD_VALUE)
    return text


def _date(value: object) -> date | None:
    """[S1] dates as the portal writes them: "DD-MM-YYYY"; anything else is unknown."""
    match = _DATE.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        return None
    day, month, year = (int(g) for g in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _amount(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        raise TaxReturnFormatError("bad_amount", BAD_AMOUNT)
    try:
        amount = Decimal(str(value).strip()) if isinstance(value, str) else Decimal(value)
    except InvalidOperation as err:
        raise TaxReturnFormatError("bad_amount", BAD_AMOUNT) from err
    if not amount.is_finite() or amount < 0 or amount >= _MAX_AMOUNT:
        raise TaxReturnFormatError("bad_amount", BAD_AMOUNT)
    return amount


def _sum(items: list[object], key: str) -> Decimal | None:
    """The sum of `key` over the invoice's items; None when no item gives it."""
    found = [_amount(i.get(key)) for i in items if isinstance(i, dict)]
    amounts = [a for a in found if a is not None]
    return sum(amounts, Decimal(0)) if amounts else None


def _tax_paid(export: dict[str, object]) -> bool:
    # TODO(verify): which key the portal emits; both are read (see the module docstring).
    raw = export.get("exp_typ", export.get("ex_tp"))
    kind = raw.strip().upper() if isinstance(raw, str) else None
    if kind == _WITH_PAYMENT:
        return True
    if kind == _WITHOUT_PAYMENT:
        return False
    raise TaxReturnFormatError("bad_export_type", BAD_EXPORT_TYPE)


def _line(line_no: int, tax_paid: bool, inv: object) -> TaxReturnExportLine:
    if not isinstance(inv, dict):
        raise TaxReturnFormatError("bad_invoice", BAD_INVOICE)
    number = _text(inv.get("inum"), "invoice_number")
    if number is None:
        raise TaxReturnFormatError("bad_invoice", BAD_INVOICE)
    raw_items = inv.get("itms")
    items: list[object] = raw_items if isinstance(raw_items, list) else []
    port = _text(inv.get("sbpcode"), "port_code")
    return TaxReturnExportLine(
        line_no=line_no,
        tax_paid=tax_paid,
        invoice_number=number,
        invoice_date=_date(inv.get("idt")),
        invoice_value=_amount(inv.get("val")),
        port_code=port.upper() if port else None,
        declaration_number=_text(inv.get("sbnum"), "declaration_number"),
        declaration_date=_date(inv.get("sbdt")),
        taxable_value=_sum(items, "txval"),
        tax_amount=_sum(items, "iamt"),
        cess_amount=_sum(items, "csamt"),
    )


def _no_constant(name: str) -> object:
    """`NaN`, `Infinity` and `-Infinity` aren't JSON numbers the portal writes."""
    raise TaxReturnFormatError("bad_value", BAD_VALUE)


def parse_gstr1(data: bytes) -> TaxReturnParsed:
    """The filer, the period and one line per export invoice of Table 6A, in file order."""
    try:
        parsed = json.loads(
            data.decode("utf-8-sig"), parse_float=Decimal, parse_constant=_no_constant
        )
    except TaxReturnFormatError:
        raise
    except (UnicodeDecodeError, ValueError) as err:
        raise TaxReturnFormatError("unreadable", NOT_JSON) from err
    if not isinstance(parsed, dict):
        raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
    gstin = parsed.get("gstin")
    fp = parsed.get("fp")
    if not isinstance(gstin, str) or not gstin.strip() or len(gstin.strip()) > 32:
        raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
    period = _FP.fullmatch(fp.strip()) if isinstance(fp, str) else None
    if period is None:
        raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
    exports = parsed.get("exp") or []
    if not isinstance(exports, list):
        raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
    lines: list[TaxReturnExportLine] = []
    for export in exports:
        if not isinstance(export, dict):
            raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
        tax_paid = _tax_paid(export)
        invoices = export.get("inv") or []
        if not isinstance(invoices, list):
            raise TaxReturnFormatError("not_gstr1", NOT_GSTR1)
        if len(lines) + len(invoices) > MAX_LINES:
            raise TaxReturnFormatError("too_many_lines", TOO_MANY.format(limit=MAX_LINES))
        for inv in invoices:
            lines.append(_line(len(lines) + 1, tax_paid, inv))
    month, year = period.groups()
    return TaxReturnParsed(
        header=TaxReturnHeader(tax_id=gstin.strip().upper(), period=f"{year}-{month}"),
        lines=tuple(lines),
    )


# --- #882 offline-tool workbook: imported here, after the helpers it reuses are defined.
from app.packs.in_.gstr1_workbook import (  # noqa: E402
    OFFLINE_TOOL_PAGE,
    OFFLINE_TOOL_ZIP,
    parse_gstr1_workbook,
)

IN_GSTR1: Final = TaxReturnKind(
    code="IN_GSTR1",
    name="GSTR-1 (Table 6A exports)",
    format=GovFileFormat.JSON,
    tax_id_type="GSTIN",
    refund_programme="IGST_REFUND",
    currency="INR",
    tax_tolerance=Decimal("1"),  # as SHIPPING_BILL.value_tolerance
    parse=parse_gstr1,
    hints=HINTS,
    # `app/packs/in_/customs.py::_sb_facts` (#703): IGST paid on the shipping bill and its amount.
    tax_paid_fact="igst_paid",
    tax_amount_fact="igst_amount",
    workbook_sheet="exp",  # --- #882
    parse_workbook=parse_gstr1_workbook,  # --- #882
    provenance=to_verify(
        GSTR1_MANUAL,
        IGST_REFUND_CODES,
        OFFLINE_TOOL_PAGE,
        OFFLINE_TOOL_ZIP,
        what=(
            "GSTN publishes no schema of the GSTR-1 JSON: confirm the key names (gstin, fp, "
            "exp, exp_typ or ex_tp, inv, inum, idt, val, sbpcode, sbnum, sbdt, itms, txval, "
            "iamt, csamt) against a real portal download, and the refund error codes for a "
            "shipping bill date or port code mismatch. The offline tool's Excel workbook (#882): "
            "worksheet exp, a summary block then the header Export Type, Invoice Number, "
            "Invoice date, Invoice Value, Port Code, Shipping Bill Number, Shipping Bill Date, "
            "Rate, Taxable Value, Cess Amount, one row per invoice and rate, no IGST column "
            "(IGST derived as taxable value x rate / 100), no GSTIN or period in the workbook."
        ),
    ),
)

TAX_RETURN_KINDS: Final = (IN_GSTR1,)

__all__ = ["IN_GSTR1", "MAX_LINES", "TAX_RETURN_KINDS", "parse_gstr1"]
