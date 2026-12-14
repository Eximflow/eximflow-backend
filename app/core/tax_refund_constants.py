"""Tax refund claims (#867): the generic statuses, stage events and the order they may follow.

The core knows a "tax refund claim" (a refund of unutilised tax credit claimed from the tax
authority for a tax id and a period) and nothing about a country's forms: a country pack declares
its refund schemes (`app/packs/tax_refunds.py`), with the document each stage is in its law
(India: GST RFD-01 to RFD-09). Statuses and amounts are folded from the claim's live stage events
(`app/services/tax_refund_service.py::fold`).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Final


class TaxRefundStatus(StrEnum):
    DRAFT = "draft"
    FILED = "filed"
    ACKNOWLEDGED = "acknowledged"
    DEFICIENCY_MEMO = "deficiency_memo"
    SHOW_CAUSE_NOTICE = "show_cause_notice"
    PROVISIONALLY_SANCTIONED = "provisionally_sanctioned"
    SANCTIONED = "sanctioned"
    REJECTED = "rejected"
    PAID = "paid"
    WITHDRAWN = "withdrawn"


class TaxRefundEventKind(StrEnum):
    """Every status but draft, plus two that don't change the status by themselves
    (`reply_filed`, `payment`)."""

    FILED = "filed"
    ACKNOWLEDGED = "acknowledged"
    DEFICIENCY_MEMO = "deficiency_memo"
    SHOW_CAUSE_NOTICE = "show_cause_notice"
    REPLY_FILED = "reply_filed"
    PROVISIONALLY_SANCTIONED = "provisionally_sanctioned"
    SANCTIONED = "sanctioned"
    REJECTED = "rejected"
    PAYMENT = "payment"
    WITHDRAWN = "withdrawn"


_S = TaxRefundStatus
_E = TaxRefundEventKind

CLOSED_TAX_REFUND_STATUSES: Final = frozenset({_S.PAID, _S.REJECTED, _S.WITHDRAWN})

# What may follow each status (anything else: 409 `tax_refund_stage_order`).
NEXT_EVENTS: Final[Mapping[TaxRefundStatus, frozenset[TaxRefundEventKind]]] = {
    _S.DRAFT: frozenset({_E.FILED, _E.WITHDRAWN}),
    _S.FILED: frozenset({_E.ACKNOWLEDGED, _E.DEFICIENCY_MEMO, _E.WITHDRAWN}),
    # FILED again: the fresh application after a deficiency memo, with a new reference.
    _S.DEFICIENCY_MEMO: frozenset({_E.REPLY_FILED, _E.FILED, _E.WITHDRAWN}),
    _S.ACKNOWLEDGED: frozenset(
        {
            _E.PROVISIONALLY_SANCTIONED,
            _E.SHOW_CAUSE_NOTICE,
            _E.SANCTIONED,
            _E.REJECTED,
            _E.WITHDRAWN,
        }
    ),
    _S.PROVISIONALLY_SANCTIONED: frozenset(
        {_E.PAYMENT, _E.SHOW_CAUSE_NOTICE, _E.SANCTIONED, _E.REJECTED}
    ),
    _S.SHOW_CAUSE_NOTICE: frozenset({_E.REPLY_FILED, _E.SANCTIONED, _E.REJECTED}),
    _S.SANCTIONED: frozenset({_E.PAYMENT}),
    _S.PAID: frozenset(),
    _S.REJECTED: frozenset(),
    _S.WITHDRAWN: frozenset(),
}

# Events that leave the status as it is.
STATUS_KEEPING_EVENTS: Final = frozenset({_E.REPLY_FILED, _E.PAYMENT})

TAX_REFUND_SUBJECT: Final = "tax_refund_claim"

__all__ = [
    "CLOSED_TAX_REFUND_STATUSES",
    "NEXT_EVENTS",
    "STATUS_KEEPING_EVENTS",
    "TAX_REFUND_SUBJECT",
    "TaxRefundEventKind",
    "TaxRefundStatus",
]
