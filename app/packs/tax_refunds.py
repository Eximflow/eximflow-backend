"""Refunds of unutilised tax credit a pack's tax law allows (#867).

Some jurisdictions refund input tax credit a business can't use up: India refunds the credit of an
exporter supplying under LUT without paying IGST (CGST Rules r.89(4)) and of a maker whose inputs
carry a higher rate than its outputs (r.89(5)). A pack declares each such refund as a
`TaxRefundScheme` (a pack fact, so it carries its sources and whether its formula has been checked
on a primary source): the figures a person enters, a pure `calculate` from those figures to the
claimable amount with every step of the working, and the document each stage of a claim is in.
The core stores claims and their stages generically (`app/core/tax_refund_constants.py`); it never
knows a country's formula and never calls a tax portal.

Pure data and functions: this module imports only `app.core` and `app.packs.facts`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from app.core.tax_refund_constants import TaxRefundEventKind
from app.packs.facts import FIELD_KEY, PackFact, _code, _text, _unique

TAX_REFUND_CODE_MAX: Final = 48
CENT: Final = Decimal("0.01")


class TaxRefundCalcError(ValueError):
    """The figures can't give a refund under the scheme (`code` names why; `detail` says it in
    words; `input` names the figure at fault, when one is)."""

    def __init__(self, code: str, detail: str, *, input: str | None = None) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.input = input


def round_amount(value: Decimal) -> Decimal:
    """An output amount: 2 decimals, half up (the arithmetic before it is at full precision)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxRefundInput:
    code: str  # lower_snake, unique in the scheme
    label: str
    help: str  # what it is, in the rule's words, with the clause
    required: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxRefundStep:
    code: str
    label: str
    formula: str  # in words/symbols: "(C + D) x Net ITC ÷ Adjusted Total Turnover"
    amount: Decimal  # rounded to 2 dp


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxRefundWorking:
    claimable_amount: Decimal  # >= 0, 2 dp
    formula_amount: Decimal  # before the ledger caps, >= 0, 2 dp
    steps: tuple[TaxRefundStep, ...]
    limited_by: str | None  # the input code of the cap that won, else None
    warnings: tuple[tuple[str, str], ...]  # (code, message)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxRefundStageTerms:
    status: TaxRefundEventKind
    document: str  # "GST RFD-08 (show cause notice)"
    legal_basis: str  # "CGST Rules r.92(3)"
    reply_days: int | None = None  # days to reply, counted from the stage's date

    def __post_init__(self) -> None:
        _text(self.document, "a stage document")
        _text(self.legal_basis, "a stage's legal basis")
        if self.reply_days is not None and self.reply_days < 1:
            raise ValueError("a reply window is at least one day")


type TaxRefundCalculate = Callable[[Mapping[str, Decimal]], TaxRefundWorking]


@dataclass(frozen=True, slots=True, kw_only=True)
class TaxRefundScheme(PackFact):
    """A refund of unutilised tax credit the pack's law allows, and how it is worked out."""

    code: str  # UPPER_SNAKE, at most 48 characters, unique per pack
    name: str
    form: str  # the application form ("GST RFD-01")
    legal_basis: str
    tax_id_type: str  # the `CompanyRegistration.type_code` the claim is filed under ("GSTIN")
    currency: str
    inputs: tuple[TaxRefundInput, ...]
    # Validated inputs in (every required code present, only known codes, each >= 0); raises
    # `TaxRefundCalcError`.
    calculate: TaxRefundCalculate
    stages: tuple[TaxRefundStageTerms, ...]  # at most one per kind

    def __post_init__(self) -> None:
        PackFact.__post_init__(self)
        _code(self.code, "a tax refund scheme code")
        if len(self.code) > TAX_REFUND_CODE_MAX:
            raise ValueError(f"a tax refund scheme code is at most {TAX_REFUND_CODE_MAX} long")
        _text(self.name, "a tax refund scheme name")
        _text(self.form, "a tax refund form")
        _text(self.legal_basis, "a tax refund scheme's legal basis")
        _code(self.tax_id_type, "a registration type")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise ValueError(f"a currency is an ISO 4217 code: {self.currency!r}")
        if not self.inputs:
            raise ValueError("a tax refund scheme has inputs")
        for item in self.inputs:
            if not FIELD_KEY.fullmatch(item.code):
                raise ValueError(f"an input code is lower_snake: {item.code!r}")
            _text(item.label, "an input label")
            _text(item.help, "an input's help")
        _unique((i.code for i in self.inputs), "input codes")
        _unique((s.status for s in self.stages), "stage kinds")

    def input(self, code: str) -> TaxRefundInput | None:
        return next((i for i in self.inputs if i.code == code), None)

    def stage(self, kind: TaxRefundEventKind | str) -> TaxRefundStageTerms | None:
        return next((s for s in self.stages if s.status == kind), None)


__all__ = [
    "CENT",
    "TaxRefundCalcError",
    "TaxRefundCalculate",
    "TaxRefundInput",
    "TaxRefundScheme",
    "TaxRefundStageTerms",
    "TaxRefundStep",
    "TaxRefundWorking",
    "round_amount",
]
