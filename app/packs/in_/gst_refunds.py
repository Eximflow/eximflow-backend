"""India: refunds of unutilised input tax credit on Form GST RFD-01 (#867).

Two refunds of accumulated ITC (CGST Act s.54(3), not read: see below), worked out from figures a person enters (from
GSTR-3B and the books). EximFlow never calls the GST portal and never files.

Sources read 2026-12-12 (official only):

- [S1] https://cbic-gst.gov.in/pdf/24092021-CGST-Rules-2017-Part-A-Rules.pdf (CBIC, CGST Rules
  2017 as amended up to 24.09.2021):
  r.89(4): "Refund Amount = (Turnover of zero-rated supply of goods + Turnover of zero-rated
  supply of services) x Net ITC ÷ Adjusted Total Turnover"; (B) "Net ITC" is ITC "availed on
  inputs and input services during the relevant period other than the input tax credit availed
  for which refund is claimed under sub-rules (4A) or (4B)"; (C) the turnover of zero-rated goods
  is the value supplied without payment of tax under bond or LUT "or the value which is 1.5 times
  the value of like goods domestically supplied by the same or, similarly placed, supplier, as
  declared by the supplier, whichever is less" (substituted by Notification 16/2020-CT of
  23.03.2020, footnote 196); (D) services on a payments-received basis; (E) Adjusted Total
  Turnover; (F) the relevant period is the period of the claim.
  r.89(5) Explanation (a): for inverted duty "Net ITC" is ITC "availed on inputs" only.
  r.90(2): acknowledgement in FORM GST RFD-02 within fifteen days of filing when complete.
  r.90(3): deficiencies in FORM GST RFD-03, "requiring him to file a fresh refund application".
  r.90(5): withdrawal in FORM GST RFD-01W before an RFD-04, RFD-05, RFD-06, RFD-07 or RFD-08.
  r.91(2)-(3): provisional refund order in FORM GST RFD-04; payment order in FORM GST RFD-05.
  r.92(3): notice in FORM GST RFD-08, reply in FORM GST RFD-09 "within a period of fifteen days of
  the receipt of such notice", then an order in FORM GST RFD-06 sanctioning "in whole or part, or
  rejecting".
- [S2] https://cbic-gst.gov.in/pdf/central-tax/NN-14-2022-English.pdf (Notification
  14/2022-Central Tax, 05.07.2022): para 8(d) replaces "tax payable on such inverted rated supply
  of goods and services" in r.89(5) by "{tax payable on such inverted rated supply of goods and
  services x (Net ITC ÷ ITC availed on inputs and input services)}"; para 8(c) adds an Explanation
  to r.89(4): the value of goods exported is the FOB value on the shipping bill or the value on
  the tax invoice, "whichever is less".
- [S3] https://cbic-gst.gov.in/pdf/Circular-181-13-2022-GST-Clarification-refund-related-issues-10112022.pdf
  (Circular 181/13/2022-GST, 10.11.2022, S. No. 1): the amended r.89(5) formula applies "in
  respect of refund applications filed on or after 05.07.2022".
- [S4] https://cbic-gst.gov.in/pdf/circular-cgst-125.pdf (Circular 125/44/2019-GST,
  18.11.2019, para 37): the portal takes the least of the r.89(4)/(5) maximum refund (on the
  combined central, state/UT and integrated tax ITC), the electronic credit ledger balance at the
  end of the tax period (after its GSTR-3B) and the balance when the application is filed.

Not read: the consolidated text after 2022 (taxinformation.cbic.gov.in did not open), so later
amendments to rr.89-92 are not ruled out; the CGST Act s.54(3) (the refund of unutilised ITC
on zero-rated supplies without payment of tax, clause (i), and on an inverted duty structure,
clause (ii): cited in `legal_basis` as a reference to verify) and s.54(6)-(7) (90 % provisional refund for
zero-rated supplies, the order within 60 days). Everything here ships `to_verify` until a tax
adviser confirms it (verify register: IN-GST-RFD01-ZERO-RATED, IN-GST-RFD01-INVERTED,
IN-GST-REFUND-STAGES, IN-GST-REFUND-LEDGER-CAP, IN-GST-REFUND-ROUNDING).

Pure: figures in, working out; no database, network or clock.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Final

from app.core.tax_refund_constants import TaxRefundEventKind as K
from app.packs.facts import to_verify
from app.packs.tax_refunds import (
    TaxRefundCalcError,
    TaxRefundInput,
    TaxRefundScheme,
    TaxRefundStageTerms,
    TaxRefundStep,
    TaxRefundWorking,
    round_amount,
)

CGST_RULES: Final = "https://cbic-gst.gov.in/pdf/24092021-CGST-Rules-2017-Part-A-Rules.pdf"
NOTIFICATION_14_2022: Final = "https://cbic-gst.gov.in/pdf/central-tax/NN-14-2022-English.pdf"
CIRCULAR_181: Final = (
    "https://cbic-gst.gov.in/pdf/"
    "Circular-181-13-2022-GST-Clarification-refund-related-issues-10112022.pdf"
)
CIRCULAR_125: Final = "https://cbic-gst.gov.in/pdf/circular-cgst-125.pdf"

ZERO: Final = Decimal(0)
LIKE_GOODS_FACTOR: Final = Decimal("1.5")  # [S1] r.89(4)(C), Notification 16/2020-CT
INVERTED_FORMULA_FROM: Final = date(2022, 7, 5)  # [S2], [S3]
# [S1] r.92(3): a reply within fifteen days. TODO(verify): the fifteen days run from the receipt
# of the notice; the default reply date counts them from the notice's date.
SHOW_CAUSE_REPLY_DAYS: Final = 15

PERIOD_END_CAP: Final = "ledger_balance_period_end"
FILING_CAP: Final = "ledger_balance_at_filing"
CAPS: Final = (PERIOD_END_CAP, FILING_CAP)

# ---------------------------------------------------------------- pack copy

LIKE_GOODS_MISSING: Final = (
    "No value of like goods supplied in India was entered, so the goods exported are taken at "
    "their full value. Rule 89(4)(C) takes the lower of that value and 1.5 times the value of "
    "like goods supplied domestically."
)
NEGATIVE_RESULT: Final = (
    "The tax payable on the inverted rated supply is more than its share of the credit, so "
    "rule 89(5) gives no refund for this period."
)
E_ZERO: Final = "The adjusted total turnover must be more than zero."
E_ZERO_RATED_TURNOVER: Final = (
    "The adjusted total turnover can't be less than the zero-rated turnover of goods and "
    "services in it."
)
E_INVERTED_TURNOVER: Final = (
    "The adjusted total turnover can't be less than the turnover of inverted rated supply in it."
)
E_ITC: Final = (
    "The ITC availed on inputs and input services must be more than zero and at least the net "
    "ITC on inputs."
)

_CAP_INPUTS: Final = (
    TaxRefundInput(
        code=PERIOD_END_CAP,
        label="Electronic credit ledger balance at the end of the period",
        help=(
            "The balance in the electronic credit ledger at the end of the tax period of the "
            "claim, after its GSTR-3B was filed (Circular 125/44/2019-GST para 37(b)). The "
            "claimable amount is never more than this."
        ),
        required=False,
    ),
    TaxRefundInput(
        code=FILING_CAP,
        label="Electronic credit ledger balance when filing",
        help=(
            "The balance in the electronic credit ledger when the refund application is filed "
            "(Circular 125/44/2019-GST para 37(c)). The claimable amount is never more than this."
        ),
        required=False,
    ),
)

# TODO(verify): the stage documents against the current rules, and the CGST Act s.54(6) (90 %
# provisional refund for zero-rated supplies) and s.54(7) (order within 60 days), not read.
_STAGES: Final = (
    TaxRefundStageTerms(
        status=K.FILED, document="GST RFD-01 (application, ARN)", legal_basis="CGST Rules r.89(1)"
    ),
    TaxRefundStageTerms(
        status=K.ACKNOWLEDGED,
        document="GST RFD-02 (acknowledgement)",
        legal_basis="CGST Rules r.90(2)",
    ),
    TaxRefundStageTerms(
        status=K.DEFICIENCY_MEMO,
        document="GST RFD-03 (deficiency memo)",
        legal_basis="CGST Rules r.90(3)",
    ),
    TaxRefundStageTerms(
        status=K.PROVISIONALLY_SANCTIONED,
        document="GST RFD-04 (provisional refund order)",
        legal_basis="CGST Rules r.91(2); CGST Act s.54(6)",
    ),
    TaxRefundStageTerms(
        status=K.PAYMENT,
        # [S1] r.91(3) as amended calls RFD-05 a "payment order" (formerly a payment advice).
        document="GST RFD-05 (payment order)",
        legal_basis="CGST Rules r.91(3), r.92(4)",
    ),
    TaxRefundStageTerms(
        status=K.SANCTIONED,
        document="GST RFD-06 (refund sanction order)",
        legal_basis="CGST Rules r.92(1), r.92(3)",
    ),
    TaxRefundStageTerms(
        status=K.REJECTED,
        document="GST RFD-06 (rejection order)",
        legal_basis="CGST Rules r.92(3)",
    ),
    TaxRefundStageTerms(
        status=K.SHOW_CAUSE_NOTICE,
        document="GST RFD-08 (show cause notice)",
        legal_basis="CGST Rules r.92(3)",
        reply_days=SHOW_CAUSE_REPLY_DAYS,
    ),
    TaxRefundStageTerms(
        status=K.REPLY_FILED, document="GST RFD-09 (reply)", legal_basis="CGST Rules r.92(3)"
    ),
    TaxRefundStageTerms(
        status=K.WITHDRAWN,
        document="GST RFD-01W (withdrawal)",
        legal_basis="CGST Rules r.90(5)",
    ),
)


# ---------------------------------------------------------------- shared steps


def _capped(
    formula: Decimal, values: Mapping[str, Decimal]
) -> tuple[Decimal, str | None, TaxRefundStep]:
    """[S4] the least of the formula amount and the ledger balances entered. `limited_by` is the
    balance that is strictly lower than the formula (the lower one when both are)."""
    # TODO(verify): Circular 125/44/2019-GST para 37 is still how the portal caps the refund.
    # TODO(verify): whether the portal rounds the refund to the rupee; amounts here are rounded
    # once to 2 decimals, half up.
    claimable, limited_by = formula, None
    for cap in CAPS:
        value = values.get(cap)
        if value is not None and value < claimable:
            claimable, limited_by = value, cap
    step = TaxRefundStep(
        code="claimable",
        label="Claimable now",
        formula="lowest of the refund amount and the credit ledger balances",
        amount=round_amount(claimable),
    )
    return round_amount(claimable), limited_by, step


# ---------------------------------------------------------------- rule 89(4)


def calculate_zero_rated(values: Mapping[str, Decimal]) -> TaxRefundWorking:
    """[S1] r.89(4): (C + D) x Net ITC ÷ Adjusted Total Turnover."""
    goods = values["zero_rated_goods_value"]
    like = values.get("like_goods_domestic_value")
    services = values.get("zero_rated_services_value", ZERO)
    net_itc = values["net_itc"]
    adjusted = values["adjusted_total_turnover"]
    warnings: list[tuple[str, str]] = []
    if like is None:
        c = goods
        warnings.append(("like_goods_value_missing", LIKE_GOODS_MISSING))
    else:
        c = min(goods, LIKE_GOODS_FACTOR * like)
    if adjusted <= 0:
        raise TaxRefundCalcError("adjusted_turnover_zero", E_ZERO, input="adjusted_total_turnover")
    if adjusted < c + services:
        raise TaxRefundCalcError(
            "turnover_inconsistent", E_ZERO_RATED_TURNOVER, input="adjusted_total_turnover"
        )
    formula = (c + services) * net_itc / adjusted
    claimable, limited_by, last = _capped(formula, values)
    steps = (
        TaxRefundStep(
            code="c_goods",
            label="Turnover of zero-rated supply of goods (C)",
            formula=(
                "lower of goods exported under LUT and 1.5 \u00d7 like goods supplied domestically"
                if like is not None
                else "goods exported under LUT (no like-goods value entered)"
            ),
            amount=round_amount(c),
        ),
        TaxRefundStep(
            code="d_services",
            label="Turnover of zero-rated supply of services (D)",
            formula="as entered",
            amount=round_amount(services),
        ),
        TaxRefundStep(
            code="formula",
            label="Refund amount",
            formula="(C + D) \u00d7 Net ITC ÷ Adjusted Total Turnover",
            amount=round_amount(formula),
        ),
        last,
    )
    return TaxRefundWorking(
        claimable_amount=claimable,
        formula_amount=round_amount(formula),
        steps=steps,
        limited_by=limited_by,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------- rule 89(5)


def calculate_inverted_duty(values: Mapping[str, Decimal]) -> TaxRefundWorking:
    """[S1] r.89(5) as amended by [S2]: {inverted turnover x Net ITC ÷ Adjusted Total Turnover}
    - {tax payable on it x (Net ITC ÷ ITC availed on inputs and input services)}; Net ITC is the
    credit on inputs only. A negative result is no refund."""
    inverted = values["inverted_turnover"]
    net_itc = values["net_itc_inputs"]
    itc_all = values["itc_inputs_and_input_services"]
    tax_payable = values["tax_payable_inverted"]
    adjusted = values["adjusted_total_turnover"]
    if adjusted <= 0:
        raise TaxRefundCalcError("adjusted_turnover_zero", E_ZERO, input="adjusted_total_turnover")
    if itc_all <= 0 or itc_all < net_itc:
        raise TaxRefundCalcError("itc_inconsistent", E_ITC, input="itc_inputs_and_input_services")
    if inverted > adjusted:
        raise TaxRefundCalcError(
            "turnover_inconsistent", E_INVERTED_TURNOVER, input="adjusted_total_turnover"
        )
    share = inverted * net_itc / adjusted
    tax_part = tax_payable * (net_itc / itc_all)
    raw = share - tax_part
    warnings: list[tuple[str, str]] = []
    if raw < 0:
        warnings.append(("negative_formula_result", NEGATIVE_RESULT))
    formula = max(raw, ZERO)
    claimable, limited_by, last = _capped(formula, values)
    steps = (
        TaxRefundStep(
            code="share",
            label="Credit share of the inverted rated supply",
            formula="Turnover of inverted rated supply \u00d7 Net ITC ÷ Adjusted Total Turnover",
            amount=round_amount(share),
        ),
        TaxRefundStep(
            code="tax_part",
            label="Tax payable on it, in proportion",
            formula="Tax payable on the inverted rated supply \u00d7 (Net ITC ÷ ITC availed on "
            "inputs and input services)",
            amount=round_amount(tax_part),
        ),
        TaxRefundStep(
            code="formula",
            label="Maximum refund amount",
            formula="share - tax part (no refund when negative)",
            amount=round_amount(formula),
        ),
        last,
    )
    return TaxRefundWorking(
        claimable_amount=claimable,
        formula_amount=round_amount(formula),
        steps=steps,
        limited_by=limited_by,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------- the schemes

IN_ITC_ZERO_RATED: Final = TaxRefundScheme(
    code="IN_ITC_ZERO_RATED",
    name="Refund of unutilised ITC: exports under LUT (zero-rated)",
    form="GST RFD-01",
    legal_basis="CGST Act s.54(3)(i); CGST Rules r.89(4)",
    tax_id_type="GSTIN",
    currency="INR",
    inputs=(
        TaxRefundInput(
            code="zero_rated_goods_value",
            label="Turnover of zero-rated supply of goods (without payment of tax)",
            help=(
                "Rule 89(4)(C): the value of goods supplied in the period without payment of "
                "tax under bond or letter of undertaking (for exports, the lower of the FOB "
                "value on the shipping bill and the invoice value), other than supplies whose "
                "refund is claimed under rule 89(4A) or (4B)."
            ),
        ),
        TaxRefundInput(
            code="like_goods_domestic_value",
            label="Value of like goods supplied domestically",
            help=(
                "Rule 89(4)(C): the value of like goods supplied in India by you or a similarly "
                "placed supplier, as you declare it. The goods turnover is capped at 1.5 times "
                "this value."
            ),
            required=False,
        ),
        TaxRefundInput(
            code="zero_rated_services_value",
            label="Turnover of zero-rated supply of services",
            help=(
                "Rule 89(4)(D): payments received in the period for zero-rated services, plus "
                "services completed in the period that were paid in advance earlier, less "
                "advances for services not yet completed."
            ),
            required=False,
        ),
        TaxRefundInput(
            code="net_itc",
            label="Net ITC",
            help=(
                "Rule 89(4)(B): input tax credit availed on inputs and input services in the "
                "period (not capital goods), other than credit whose refund is claimed under "
                "rule 89(4A) or (4B)."
            ),
        ),
        TaxRefundInput(
            code="adjusted_total_turnover",
            label="Adjusted total turnover",
            help=(
                "Rule 89(4)(E): the turnover in the State or Union territory (without services) "
                "plus zero-rated and non-zero-rated services, excluding exempt supplies other "
                "than zero-rated ones and supplies refunded under rule 89(4A) or (4B)."
            ),
        ),
        *_CAP_INPUTS,
    ),
    calculate=calculate_zero_rated,
    stages=_STAGES,
    provenance=to_verify(
        CGST_RULES,
        NOTIFICATION_14_2022,
        CIRCULAR_125,
        what=(
            "A tax adviser confirms the rule 89(4) formula and the definitions (B)-(E) against "
            "the current consolidated CGST Rules (read on the 24.09.2021 CBIC text and "
            "Notification 14/2022-CT), including the 1.5 times like-goods cap of Notification "
            "16/2020-CT (23.03.2020)."
        ),
    ),
)

IN_ITC_INVERTED_DUTY: Final = TaxRefundScheme(
    code="IN_ITC_INVERTED_DUTY",
    name="Refund of unutilised ITC: inverted duty structure",
    form="GST RFD-01",
    legal_basis="CGST Act s.54(3)(ii); CGST Rules r.89(5)",
    tax_id_type="GSTIN",
    currency="INR",
    inputs=(
        TaxRefundInput(
            code="inverted_turnover",
            label="Turnover of inverted rated supply of goods and services",
            help=(
                "Rule 89(5): the turnover in the period of the supplies whose output rate is "
                "lower than the rate on their inputs."
            ),
        ),
        TaxRefundInput(
            code="net_itc_inputs",
            label="Net ITC on inputs",
            help=(
                "Rule 89(5) Explanation (a): input tax credit availed on inputs (not input "
                "services) in the period, other than credit refunded under rule 89(4A) or (4B)."
            ),
        ),
        TaxRefundInput(
            code="itc_inputs_and_input_services",
            label="ITC availed on inputs and input services",
            help=(
                "Rule 89(5) as amended by Notification 14/2022-CT: the credit availed on inputs "
                "and input services in the period."
            ),
        ),
        TaxRefundInput(
            code="tax_payable_inverted",
            label="Tax payable on the inverted rated supply",
            help="Rule 89(5): the tax payable on that inverted rated supply in the period.",
        ),
        TaxRefundInput(
            code="adjusted_total_turnover",
            label="Adjusted total turnover",
            help="Rule 89(5) Explanation (b): as defined in rule 89(4)(E).",
        ),
        *_CAP_INPUTS,
    ),
    calculate=calculate_inverted_duty,
    stages=_STAGES,
    # [S3] the substituted formula applies to applications filed on or after 05.07.2022.
    effective_from=INVERTED_FORMULA_FROM,
    provenance=to_verify(
        CGST_RULES,
        NOTIFICATION_14_2022,
        CIRCULAR_181,
        CIRCULAR_125,
        what=(
            "A tax adviser confirms the rule 89(5) formula as substituted by Notification "
            "14/2022-CT (applications filed on or after 05.07.2022, Circular 181/13/2022-GST) "
            "and that Net ITC is the credit on inputs only, against the current consolidated "
            "CGST Rules."
        ),
    ),
)

TAX_REFUND_SCHEMES: Final = (IN_ITC_ZERO_RATED, IN_ITC_INVERTED_DUTY)

__all__ = [
    "IN_ITC_INVERTED_DUTY",
    "IN_ITC_ZERO_RATED",
    "TAX_REFUND_SCHEMES",
    "calculate_inverted_duty",
    "calculate_zero_rated",
]
