"""#867 tax refund claims: unutilised tax credit refunds (India: GST RFD-01), the calculator and the
claim register. Input labels, help and warnings are pack copy (`app/packs/<iso2>/`)."""

from __future__ import annotations

from typing import Final

TAX_REFUNDS: Final[dict[str, str]] = {
    "not_found": "We couldn't find that refund claim.",
    "event_not_found": "We couldn't find that stage on this claim.",
    "scheme_unknown": "{scheme} isn't a refund scheme of your country pack in force today.",
    "input_missing": "Enter {input}: the scheme needs it.",
    "input_unknown": "{input} isn't a figure this refund scheme takes.",
    "amount_precision": "{currency} amounts can't have that many decimal places.",
    "tax_id_unknown": (
        "The company this claim belongs to holds no {type} {tax_id}. Add it under registrations "
        "first."
    ),
    "period_order": "The period can't end before it starts.",
    "tax_refund_exists": (
        "There's already an open claim under this scheme for {tax_id} and this period."
    ),
    "tax_refund_filed": (
        "This claim was filed, so its period and figures are kept as filed. Only the notes, "
        "the filing deadline and the stages can change."
    ),
    "tax_refund_closed": "This claim is {status}, so no more stages can be recorded.",
    "tax_refund_stage_order": "{kind} can't follow {status} on this claim.",
    "amount_required": "Enter the amount for this stage.",
    "reference_required": "Enter the application reference (ARN) for this stage.",
    "note_required": "Say why the claim is withdrawn.",
    "exceeds_claimed": "That is more than the {claimed} claimed.",
    "event_date_future": "The date can't be after today.",
    "event_date_order": "The date can't be before the previous stage's date ({previous}).",
    "not_latest_event": "Only the latest stage can be reversed. Reverse the later ones first.",
    "event_reversed": "That stage was already reversed.",
    "reversal_reason": "Say why the stage is reversed.",
    # Audit summaries (with amounts; events carry none).
    "created": "Refund claim {scheme} for {tax_id}, {period} recorded: {amount} calculated",
    "updated": "Refund claim {scheme} for {tax_id}, {period} changed",
    "recalculated": (
        "Refund claim {scheme} for {tax_id}, {period} recalculated: {before} to {amount}"
    ),
    "stage_recorded": "Refund claim {scheme} for {tax_id}: {kind} recorded{amount}",
    "stage_reversed": "Refund claim {scheme} for {tax_id}: {kind} reversed: {reason}",
}
TAX_REFUND_STATUS_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "filed": "Filed",
    "acknowledged": "Acknowledged",
    "deficiency_memo": "Deficiency memo",
    "show_cause_notice": "Show-cause notice",
    "provisionally_sanctioned": "Provisionally sanctioned",
    "sanctioned": "Sanctioned",
    "rejected": "Rejected",
    "paid": "Paid",
    "withdrawn": "Withdrawn",
}
TAX_REFUND_EVENT_LABELS: Final[dict[str, str]] = {
    "filed": "Filed",
    "acknowledged": "Acknowledged",
    "deficiency_memo": "Deficiency memo received",
    "show_cause_notice": "Show-cause notice received",
    "reply_filed": "Reply filed",
    "provisionally_sanctioned": "Provisionally sanctioned",
    "sanctioned": "Sanctioned",
    "rejected": "Rejected",
    "payment": "Refund received",
    "withdrawn": "Withdrawn",
}
TAX_REFUND_EVENTS: Final[dict[str, str]] = {
    "tax_refund.created": "Refund claim recorded",
    "tax_refund.updated": "Refund claim changed",
    "tax_refund.stage_recorded": "Refund claim stage recorded",
    "tax_refund.stage_reversed": "Refund claim stage reversed",
}

from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
