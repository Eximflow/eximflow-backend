"""Money at risk (#661, ADR 0701): money the business is about to lose or has left unclaimed, one
line per record, from deterministic rules over existing records (most of them the alerts feed's)."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class MoneyAtRiskKind(StrEnum):
    """In this order everywhere (the `kinds` totals of the response)."""

    INCENTIVE_UNCLAIMED = "incentive_unclaimed"
    INCENTIVE_NOT_CREDITED = "incentive_not_credited"
    SCRIP_EXPIRING = "scrip_expiring"
    PROCEEDS_DEADLINE = "proceeds_deadline"
    EBRC_MISSING = "ebrc_missing"
    FORWARD_COVER_UNUSED = "forward_cover_unused"
    LC_PRESENTATION_CLOSING = "lc_presentation_closing"
    # --- #672 refunds held and bank charges
    REFUND_HELD = "refund_held"
    BANK_OVERCHARGE = "bank_overcharge"
    # --- #998 money at risk: proceeds near the regulator's limit (the #885 alert)
    PROCEEDS_CAUTION_RISK = "proceeds_caution_risk"
    # --- #909 unpaid scrip sales (last member)
    SCRIP_SALE_UNPAID = "scrip_sale_unpaid"


class MoneyAtRiskResolution(StrEnum):
    # The money came in (or the risk was acted on in full).
    RECOVERED = "recovered"
    # The money is gone (claim rejected or expired, scrip lapsed, LC or cover expired).
    LOST = "lost"
    # The rule no longer applies (record cancelled, archived, moved into another kind).
    CLEARED = "cleared"


class SuggestedActionCode(StrEnum):
    FILE_CLAIM = "file_claim"
    CLEAR_BLOCKER = "clear_blocker"
    FOLLOW_UP_CLAIM = "follow_up_claim"
    USE_OR_TRANSFER_SCRIP = "use_or_transfer_scrip"
    REQUEST_EXTENSION = "request_extension"
    CHASE_BUYER = "chase_buyer"
    CHASE_BANK_CERTIFICATE = "chase_bank_certificate"
    USE_OR_ROLL_OVER_COVER = "use_or_roll_over_cover"
    PRESENT_DOCUMENTS = "present_documents"
    # --- #672 refunds held and bank charges
    FOLLOW_UP_REFUND = "follow_up_refund"
    DISPUTE_BANK_CHARGES = "dispute_bank_charges"
    # --- #998 money at risk: proceeds near the regulator's limit
    CHASE_BUYER_BEFORE_LIMIT = "chase_buyer_before_limit"
    # --- #909 unpaid scrip sales (last member)
    CHASE_SCRIP_BUYER = "chase_scrip_buyer"


# A scrip with a balance is listed this many days before it expires.
SCRIP_WINDOW_DAYS: Final = 90
# ... and is critical in the alerts feed inside this many days.
SCRIP_CRITICAL_DAYS: Final = 15
# An unclaimed incentive is a warning in the feed this many days before its claim deadline.
INCENTIVE_CLAIM_WARNING_DAYS: Final = 30
# The list returns at most this many lines (the totals count every line).
MONEY_AT_RISK_MAX_ITEMS: Final = 200

MONEY_AT_RISK_SNAPSHOT_TASK: Final = "eximflow.money_at_risk.snapshot_scan"
MONEY_AT_RISK_TENANT_TASK: Final = "eximflow.money_at_risk.snapshot_tenant"
MONEY_AT_RISK_REFRESHED: Final = "money_at_risk.refreshed"
MONEY_AT_RISK_SUBJECT: Final = "money_at_risk"


def money_key(kind: MoneyAtRiskKind | str, subject_type: str, subject_id: object) -> str:
    """The alert key format (`kind:subject_type:subject_id`) with the money kind."""
    value = kind.value if isinstance(kind, MoneyAtRiskKind) else kind
    return f"{value}:{subject_type}:{subject_id}"


# --- #672 refunds held and bank charges
# An automatic export refund still unpaid this many days after the export declaration is "held"
# (EximFlow's alert threshold, not a legal period).
REFUND_HELD_AFTER_DAYS: Final = 30
# Bank charges above the agreed tariff are listed for receipts this many days old at most.
BANK_CHARGE_DISPUTE_DAYS: Final = 90
# The kinds computed from records directly, with no alerts-feed kind behind them.
NO_FEED_KINDS: Final = (
    MoneyAtRiskKind.REFUND_HELD,
    MoneyAtRiskKind.BANK_OVERCHARGE,
    MoneyAtRiskKind.SCRIP_SALE_UNPAID,  # --- #909
)
BANK_CHARGE_TARIFF_SUBJECT: Final = "bank_charge_tariff"


# --- #876 bank charge disputes
class ChargeDisputeOutcome(StrEnum):
    """The bank's answer to a request to refund bank charges above the agreed tariff."""

    REFUNDED = "refunded"
    DECLINED = "declined"


BANK_CHARGE_DISPUTE_SUBJECT: Final = "bank_charge_dispute"


# --- #998 money at risk: proceeds near the regulator's limit
# Kinds whose money is already counted under another kind (a caution alert only fires for a bill
# already overdue, listed under `proceeds_deadline`): listed with their own kind total, but left
# out of the grand total, the dashboard figure and the recovered figure.
NOT_IN_GRAND_TOTAL: Final = frozenset({MoneyAtRiskKind.PROCEEDS_CAUTION_RISK})


# --- #909 unpaid scrip sales
# The subject type of a `scrip_sale_unpaid` line: the sale's movement id (not a `SubjectType`).
SCRIP_SALE_SUBJECT: Final = "scrip_sale"
