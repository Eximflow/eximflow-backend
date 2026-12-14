"""Variance and its driver for the margin report (#313, ADR 0394): the groups are built from the
margin's own cost lines and the realised FX, so they add up to the variance. Hermetic."""

from __future__ import annotations

import uuid
from decimal import Decimal

from app.schemas.margin import MarginLineRead, MarginRead
from app.services.margin_service import LINE_KEYS
from app.services.report_margin_freight import variance_and_driver

D = Decimal
INCOME = {"revenue", "incentives"}


def read(
    costed: dict[str, str],
    actual: dict[str, str],
    *,
    fx_loss: str | None = None,
    fx_gain: str | None = None,
) -> MarginRead:
    lines = []
    for key in LINE_KEYS:
        c, a = costed.get(key), actual.get(key)
        kind = "income" if key in INCOME else "cost"
        if key == "fx":
            kind = "cost" if fx_loss else "income"
            a = fx_loss or fx_gain
        lines.append(
            MarginLineRead(
                key=key,
                label=key,
                kind=kind,  # type: ignore[arg-type]
                costed=None if c is None else D(c),
                actual=None if a is None else D(a),
            )
        )
    sid = uuid.uuid4()
    return MarginRead(
        subject_type="shipment",
        subject_id=sid,
        shipment_id=sid,
        currency="USD",
        lines=lines,
        costed_margin=None,
        actual_margin=None,
        costed_margin_pct=None,
        actual_margin_pct=None,
        amounts_visible=True,
        provisional=False,
        provisional_reasons=[],
        unconverted=False,
    )


def test_a_realised_fx_loss_with_equal_costs_is_the_driver() -> None:
    costs = {"freight": "1000.00", "customs_broker": "200.00"}
    variance, driver = variance_and_driver(read(costs, dict(costs), fx_loss="150.00"))
    assert variance == D("-150.00")
    assert driver == "fx"


def test_a_realised_fx_gain_moves_the_variance_the_other_way() -> None:
    costs = {"freight": "1000.00"}
    variance, driver = variance_and_driver(read(costs, dict(costs), fx_gain="40.00"))
    assert variance == D("40.00")
    assert driver == "fx"


def test_the_variance_is_the_sum_of_the_groups_and_bank_charges_fall_in_other() -> None:
    costed = {"product_cost": "5000.00", "freight": "700.00", "bank_charges": "10.00"}
    actual = {
        "product_cost": "5000.00",
        "freight": "800.00",
        "bank_charges": "60.00",
        "inland": "30.00",
    }
    variance, driver = variance_and_driver(read(costed, actual, fx_loss="20.00"))
    # freight -100, local (inland) -30, other (bank charges) -50, fx -20.
    assert variance == D("-200.00")
    assert driver == "freight"
    # Bank charges alone: `other` is the group.
    only = variance_and_driver(read({"bank_charges": "10.00"}, {"bank_charges": "60.00"}))
    assert only == (D("-50.00"), "other")


def test_no_variance_no_driver_and_unknown_without_both_sides() -> None:
    same = {"freight": "300.00"}
    assert variance_and_driver(read(same, dict(same))) == (D("0.00"), "none")
    assert variance_and_driver(read(same, {})) == (None, None)
    assert variance_and_driver(read({}, same)) == (None, None)
    # Offsetting differences leave a zero variance: nothing to blame.
    zero = variance_and_driver(
        read({"freight": "100.00", "inland": "100.00"}, {"freight": "150.00", "inland": "50.00"})
    )
    assert zero == (D("0.00"), "none")
