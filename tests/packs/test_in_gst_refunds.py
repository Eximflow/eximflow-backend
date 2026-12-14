"""India's unutilised-ITC refund schemes (#867): the rule 89(4) and 89(5) calculators, the scheme
validation and the pack-fact keys. Figures are synthetic."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from app.core.rules_constants import FactStatus
from app.core.tax_refund_constants import TaxRefundEventKind
from app.packs.facts import to_verify
from app.packs.registry import get_pack
from app.packs.tax_refunds import (
    TaxRefundCalcError,
    TaxRefundInput,
    TaxRefundScheme,
    TaxRefundStageTerms,
    TaxRefundWorking,
)

D = Decimal


def _zero_rated(**kw: str) -> TaxRefundWorking:
    scheme = get_pack("IN").tax_refund_scheme("IN_ITC_ZERO_RATED")
    assert scheme is not None
    return scheme.calculate({k: D(v) for k, v in kw.items()})


def _inverted(**kw: str) -> TaxRefundWorking:
    scheme = get_pack("IN").tax_refund_scheme("IN_ITC_INVERTED_DUTY", date(2026, 12, 1))
    assert scheme is not None
    return scheme.calculate({k: D(v) for k, v in kw.items()})


def _steps(w: TaxRefundWorking) -> dict[str, Decimal]:
    return {s.code: s.amount for s in w.steps}


def test_rule_89_4_cases() -> None:
    # The AC1 figures: C = min(8,000,000, 1.5 x 6,000,000), the filing balance caps it.
    w = _zero_rated(
        zero_rated_goods_value="8000000",
        like_goods_domestic_value="6000000",
        net_itc="900000",
        adjusted_total_turnover="10000000",
        ledger_balance_period_end="1000000",
        ledger_balance_at_filing="600000",
    )
    assert _steps(w) == {
        "c_goods": D("8000000.00"),
        "d_services": D("0.00"),
        "formula": D("720000.00"),
        "claimable": D("600000.00"),
    }
    assert (w.formula_amount, w.claimable_amount, w.limited_by) == (
        D("720000.00"),
        D("600000.00"),
        "ledger_balance_at_filing",
    )
    assert w.warnings == ()
    assert all(s.label and s.formula for s in w.steps)

    # The 1.5x cap wins: C = 1.5 x 4,000,000 = 6,000,000.
    w = _zero_rated(
        zero_rated_goods_value="8000000",
        like_goods_domestic_value="4000000",
        net_itc="900000",
        adjusted_total_turnover="10000000",
    )
    assert _steps(w)["c_goods"] == D("6000000.00")
    assert w.formula_amount == D("540000.00")
    # Caps absent: the formula amount is claimable, nothing limits it.
    assert (w.claimable_amount, w.limited_by) == (D("540000.00"), None)

    # Services only (goods 0), and a period-end balance that caps it.
    w = _zero_rated(
        zero_rated_goods_value="0",
        like_goods_domestic_value="0",
        zero_rated_services_value="2500000",
        net_itc="400000",
        adjusted_total_turnover="5000000",
        ledger_balance_period_end="150000",
    )
    assert _steps(w)["d_services"] == D("2500000.00")
    assert w.formula_amount == D("200000.00")
    assert (w.claimable_amount, w.limited_by) == (D("150000.00"), "ledger_balance_period_end")

    # Without the like-goods value: the goods value, with a warning.
    w = _zero_rated(
        zero_rated_goods_value="8000000", net_itc="900000", adjusted_total_turnover="10000000"
    )
    assert _steps(w)["c_goods"] == D("8000000.00")
    assert [code for code, _ in w.warnings] == ["like_goods_value_missing"]

    # Rounding once, half up at 0.005 (banker's rounding would give 1.00).
    w = _zero_rated(
        zero_rated_goods_value="1",
        like_goods_domestic_value="1",
        net_itc="1.005",
        adjusted_total_turnover="1",
    )
    assert w.formula_amount == D("1.01")
    w = _zero_rated(
        zero_rated_goods_value="1",
        like_goods_domestic_value="1",
        net_itc="1.0049",
        adjusted_total_turnover="1",
    )
    assert w.formula_amount == D("1.00")

    # E = 0 and E < C + D.
    with pytest.raises(TaxRefundCalcError) as err:
        _zero_rated(zero_rated_goods_value="0", net_itc="10", adjusted_total_turnover="0")
    assert err.value.code == "adjusted_turnover_zero"
    with pytest.raises(TaxRefundCalcError) as err:
        _zero_rated(
            zero_rated_goods_value="900",
            zero_rated_services_value="200",
            net_itc="10",
            adjusted_total_turnover="1000",
        )
    assert err.value.code == "turnover_inconsistent"


def test_rule_89_5_cases_and_scheme_facts() -> None:
    # The AC2 figures, at full precision then rounded.
    w = _inverted(
        inverted_turnover="5000000",
        net_itc_inputs="800000",
        itc_inputs_and_input_services="1000000",
        tax_payable_inverted="250000",
        adjusted_total_turnover="6000000",
    )
    assert _steps(w) == {
        "share": D("666666.67"),
        "tax_part": D("200000.00"),
        "formula": D("466666.67"),
        "claimable": D("466666.67"),
    }
    assert (w.claimable_amount, w.limited_by, w.warnings) == (D("466666.67"), None, ())
    # Full precision before rounding: share 1.005, tax part 0.00005, formula 1.00495 -> 1.00
    # (rounding the steps first would give 1.01 - 0.00 = 1.01).
    w = _inverted(
        inverted_turnover="1",
        net_itc_inputs="1.0050",
        itc_inputs_and_input_services="2.0100",
        tax_payable_inverted="0.0001",
        adjusted_total_turnover="1",
    )
    assert _steps(w)["share"] == D("1.01")
    assert w.formula_amount == D("1.00")

    # The tax part exceeds the share: no refund, with a warning.
    w = _inverted(
        inverted_turnover="1000000",
        net_itc_inputs="100000",
        itc_inputs_and_input_services="100000",
        tax_payable_inverted="500000",
        adjusted_total_turnover="2000000",
        ledger_balance_at_filing="10",
    )
    assert w.formula_amount == D("0.00")
    assert w.claimable_amount == D("0.00")
    assert w.limited_by is None
    assert [code for code, _ in w.warnings] == ["negative_formula_result"]

    for kw, code in (
        ({"itc_inputs_and_input_services": "700000"}, "itc_inconsistent"),
        ({"itc_inputs_and_input_services": "0", "net_itc_inputs": "0"}, "itc_inconsistent"),
        ({"adjusted_total_turnover": "0"}, "adjusted_turnover_zero"),
        ({"inverted_turnover": "6000001"}, "turnover_inconsistent"),
    ):
        values = {
            "inverted_turnover": "5000000",
            "net_itc_inputs": "800000",
            "itc_inputs_and_input_services": "1000000",
            "tax_payable_inverted": "250000",
            "adjusted_total_turnover": "6000000",
            **kw,
        }
        with pytest.raises(TaxRefundCalcError) as err:
            _inverted(**values)
        assert err.value.code == code

    # The IN facts: keyed after #864's, both to verify, official sources only.
    pack = get_pack("IN")
    keys = [k for k, _ in pack.keyed_facts()]
    assert "tax_refund_scheme:IN_ITC_ZERO_RATED" in keys
    inverted_key = next(k for k in keys if k.startswith("tax_refund_scheme:IN_ITC_INVERTED_DUTY"))
    assert inverted_key == "tax_refund_scheme:IN_ITC_INVERTED_DUTY:2022-07-05.."
    assert keys.index("tax_refund_scheme:IN_ITC_ZERO_RATED") > max(
        i for i, k in enumerate(keys) if k.startswith("tax_return:")
    )
    for scheme in pack.tax_refund_schemes:
        assert scheme.status is FactStatus.TO_VERIFY
        assert scheme.provenance.verify
        assert all(s.startswith("https://cbic-gst.gov.in/") for s in scheme.provenance.sources)
        assert (scheme.form, scheme.tax_id_type, scheme.currency) == ("GST RFD-01", "GSTIN", "INR")
        assert {s.status for s in scheme.stages} == set(TaxRefundEventKind)
        notice = scheme.stage(TaxRefundEventKind.SHOW_CAUSE_NOTICE)
        assert notice is not None
        assert notice.reply_days == 15
        assert notice.document.startswith("GST RFD-08")
        withdrawal = scheme.stage(TaxRefundEventKind.WITHDRAWN)
        assert withdrawal is not None
        assert withdrawal.document.startswith("GST RFD-01W")
    # The substituted 89(5) formula is in force from 05.07.2022 only; 89(4) has no start.
    assert pack.tax_refund_scheme("IN_ITC_INVERTED_DUTY", date(2022, 7, 4)) is None
    assert pack.tax_refund_scheme("in_itc_inverted_duty", date(2022, 7, 5)) is not None
    assert pack.tax_refund_scheme("IN_ITC_ZERO_RATED", date(2018, 1, 1)) is not None
    # A pack without schemes.
    assert get_pack("DE").tax_refund_schemes == ()

    # Validation in __post_init__.
    with pytest.raises(ValueError, match="UPPER_SNAKE"):
        _scheme(code="bad code")
    with pytest.raises(ValueError, match="at most 48"):
        _scheme(code="A" * 49)
    with pytest.raises(ValueError, match="ISO 4217"):
        _scheme(currency="inr")
    with pytest.raises(ValueError, match="input codes are listed once"):
        _scheme(inputs=(_input("a"), _input("a")))
    with pytest.raises(ValueError, match="lower_snake"):
        _scheme(inputs=(_input("Bad"),))
    with pytest.raises(ValueError, match="stage kinds are listed once"):
        _scheme(stages=(_stage(), _stage()))
    with pytest.raises(ValueError, match="non-empty and trimmed"):
        _scheme(form=" GST RFD-01")
    with pytest.raises(ValueError, match="reply window"):
        _stage(reply_days=0)
    assert _scheme().code == "SYN_REFUND"


def _input(code: str) -> TaxRefundInput:
    return TaxRefundInput(code=code, label="A figure", help="What it is.")


def _stage(**kw: Any) -> TaxRefundStageTerms:
    values: dict[str, Any] = {
        "status": TaxRefundEventKind.FILED,
        "document": "Form 1",
        "legal_basis": "Rule 1",
        **kw,
    }
    return TaxRefundStageTerms(**values)


def _calc(values: Any) -> TaxRefundWorking:
    return TaxRefundWorking(
        claimable_amount=D(0), formula_amount=D(0), steps=(), limited_by=None, warnings=()
    )


def _scheme(**kw: Any) -> TaxRefundScheme:
    values: dict[str, Any] = {
        "code": "SYN_REFUND",
        "name": "Synthetic refund",
        "form": "Form 1",
        "legal_basis": "Rule 1",
        "tax_id_type": "VAT",
        "currency": "EUR",
        "inputs": (_input("turnover"),),
        "calculate": _calc,
        "stages": (_stage(),),
        "provenance": to_verify("https://example.test/synthetic-rule", what="the formula"),
        **kw,
    }
    return TaxRefundScheme(**values)
