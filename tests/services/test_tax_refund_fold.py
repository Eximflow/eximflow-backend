"""The pure fold of a tax refund claim's stages (#867): every row of `NEXT_EVENTS`, the amounts,
outstanding, paid-on-sanction and the reply deadline. Synthetic figures."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.core.tax_refund_constants import (
    CLOSED_TAX_REFUND_STATUSES,
    NEXT_EVENTS,
    TaxRefundEventKind,
    TaxRefundStatus,
)
from app.services.tax_refund_service import (
    ClaimState,
    FoldError,
    StageEvent,
    fold,
    next_events,
    step,
)

D = Decimal
E = TaxRefundEventKind
S = TaxRefundStatus
ON = date(2026, 11, 1)


def ev(kind: E, **kw: object) -> StageEvent:
    defaults: dict[E, dict[str, object]] = {
        E.FILED: {"amount": D("600000"), "reference": "AA2406260012345"},
        E.PROVISIONALLY_SANCTIONED: {"amount": D("540000")},
        E.SANCTIONED: {"amount": D("550000")},
        E.PAYMENT: {"amount": D("100")},
        E.WITHDRAWN: {"note": "Filed under the wrong GSTIN"},
    }
    values = {**defaults.get(kind, {}), **kw}
    return StageEvent(kind=kind.value, on=ON, **values)  # type: ignore[arg-type]


# A path of events reaching each status (from draft).
PATHS: dict[S, list[E]] = {
    S.DRAFT: [],
    S.FILED: [E.FILED],
    S.DEFICIENCY_MEMO: [E.FILED, E.DEFICIENCY_MEMO],
    S.ACKNOWLEDGED: [E.FILED, E.ACKNOWLEDGED],
    S.PROVISIONALLY_SANCTIONED: [E.FILED, E.ACKNOWLEDGED, E.PROVISIONALLY_SANCTIONED],
    S.SHOW_CAUSE_NOTICE: [E.FILED, E.ACKNOWLEDGED, E.SHOW_CAUSE_NOTICE],
    S.SANCTIONED: [E.FILED, E.ACKNOWLEDGED, E.SANCTIONED],
    S.PAID: [E.FILED, E.ACKNOWLEDGED, E.SANCTIONED, E.PAYMENT],
    S.REJECTED: [E.FILED, E.ACKNOWLEDGED, E.REJECTED],
    S.WITHDRAWN: [E.WITHDRAWN],
}


def _reach(status: S) -> ClaimState:
    events = [ev(k) for k in PATHS[status]]
    if status is S.PAID:
        events[-1] = ev(E.PAYMENT, amount=D("550000"))
    state = fold(events)
    assert state.status is status
    return state


def test_fold_rules() -> None:
    # Every row of NEXT_EVENTS: what may follow is accepted, everything else refused with the
    # allowed list (or as closed).
    assert set(NEXT_EVENTS) == set(S)
    for status in S:
        state = _reach(status)
        assert next_events(status) == [k for k in E if k in NEXT_EVENTS[status]]
        for kind in E:
            event = ev(kind, amount=D("1")) if kind in (E.PAYMENT,) else ev(kind)
            if kind in NEXT_EVENTS[status]:
                after = step(state, event)
                if kind not in (E.REPLY_FILED, E.PAYMENT):
                    assert after.status in (S(kind.value), S.PAID)
                else:
                    assert after.status is status
                continue
            with pytest.raises(FoldError) as err:
                step(state, event)
            if status in CLOSED_TAX_REFUND_STATUSES:
                assert (err.value.code, err.value.http_status) == ("tax_refund_closed", 409)
            else:
                assert (err.value.code, err.value.http_status) == ("tax_refund_stage_order", 409)
                assert err.value.details["allowed"] == [k.value for k in next_events(status)]

    # The AC3 path: amounts, the reply deadline set and cleared, rejected part, paid.
    notice_due = date(2026, 12, 5)
    s = fold([ev(E.FILED), ev(E.ACKNOWLEDGED)])
    assert (s.claimed_amount, s.arn, s.filed_on) == (D("600000"), "AA2406260012345", ON)
    assert s.outstanding_amount == D("600000")
    s = step(s, ev(E.SHOW_CAUSE_NOTICE, reply_due_on=notice_due))
    assert (s.status, s.reply_due_on) == (S.SHOW_CAUSE_NOTICE, notice_due)
    s = step(s, ev(E.REPLY_FILED))
    assert (s.status, s.reply_due_on) == (S.SHOW_CAUSE_NOTICE, None)
    s = step(s, ev(E.SANCTIONED, amount=D("550000")))
    assert (s.sanctioned_amount, s.rejected_amount) == (D("550000"), D("50000"))
    assert s.outstanding_amount == D("550000")
    s = step(s, ev(E.PAYMENT, amount=D("200000")))
    assert (s.status, s.received_amount, s.outstanding_amount) == (
        S.SANCTIONED,
        D("200000"),
        D("350000"),
    )
    s = step(s, ev(E.PAYMENT, amount=D("350000")))
    assert (s.status, s.outstanding_amount) == (S.PAID, D("0"))

    # A later status event clears an open deadline; a payment keeps it.
    s = fold([ev(E.FILED), ev(E.DEFICIENCY_MEMO, reply_due_on=date(2026, 12, 10))])
    assert s.reply_due_on == date(2026, 12, 10)
    assert step(s, ev(E.FILED, reference="AA2406260099999")).reply_due_on is None
    memo_without_date = fold([ev(E.FILED), ev(E.DEFICIENCY_MEMO)])
    assert memo_without_date.reply_due_on is None
    s = fold([ev(E.FILED), ev(E.ACKNOWLEDGED), ev(E.PROVISIONALLY_SANCTIONED)])
    s = step(s, ev(E.SHOW_CAUSE_NOTICE, reply_due_on=date(2026, 12, 20)))
    assert step(s, ev(E.REJECTED)).reply_due_on is None

    # Paid on sanction: payments that already cover a later sanction land on paid.
    s = fold(
        [
            ev(E.FILED),
            ev(E.DEFICIENCY_MEMO),
            ev(E.FILED, reference="AA2406260099999", amount=D("540000")),
            ev(E.ACKNOWLEDGED),
            ev(E.PROVISIONALLY_SANCTIONED, amount=D("540000")),
            ev(E.PAYMENT, amount=D("540000")),
        ]
    )
    assert (s.status, s.arn, s.provisional_amount) == (
        S.PROVISIONALLY_SANCTIONED,
        "AA2406260099999",
        D("540000"),
    )
    assert s.outstanding_amount == D("0")
    s = step(s, ev(E.SANCTIONED, amount=D("540000")))
    assert (s.status, s.rejected_amount, s.outstanding_amount) == (S.PAID, D("0"), D("0"))

    # Rejected: the whole claim; closed claims owe nothing.
    s = fold([ev(E.FILED), ev(E.ACKNOWLEDGED), ev(E.REJECTED)])
    assert (s.sanctioned_amount, s.rejected_amount, s.outstanding_amount) == (
        D("0"),
        D("600000"),
        D("0"),
    )
    assert fold([]).outstanding_amount == D("0")

    # Required fields and limits.
    for event, code in (
        (ev(E.FILED, amount=None), "amount_required"),
        (ev(E.FILED, reference=None), "reference_required"),
        (ev(E.WITHDRAWN, note=None), "note_required"),
        (ev(E.WITHDRAWN, note="  "), "note_required"),
    ):
        with pytest.raises(FoldError) as err:
            step(ClaimState(), event)
        assert (err.value.code, err.value.http_status) == (code, 422)
    acknowledged = fold([ev(E.FILED), ev(E.ACKNOWLEDGED)])
    for event, code in (
        (ev(E.SANCTIONED, amount=D("600000.01")), "exceeds_claimed"),
        (ev(E.PROVISIONALLY_SANCTIONED, amount=D("700000")), "exceeds_claimed"),
        (ev(E.SANCTIONED, amount=None), "amount_required"),
    ):
        with pytest.raises(FoldError) as err:
            step(acknowledged, event)
        assert err.value.code == code
    provisional = step(acknowledged, ev(E.PROVISIONALLY_SANCTIONED))
    paid_some = step(provisional, ev(E.PAYMENT, amount=D("599999")))
    with pytest.raises(FoldError) as err:
        step(paid_some, ev(E.PAYMENT, amount=D("2")))
    assert err.value.code == "exceeds_claimed"
    # A sanction equal to the claim rejects nothing.
    assert step(acknowledged, ev(E.SANCTIONED, amount=D("600000"))).rejected_amount == D("0")
