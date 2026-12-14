"""#125 approvals from the phone: approval cards, button replies and step-up errors."""

from __future__ import annotations

from typing import Final

PHONE_APPROVALS: Final[dict[str, str]] = {
    # Approval card (template params and button titles).
    "button_approve": "Approve",
    "button_reject": "Reject",
    "card_none": "-",
    "card_tier_a": "Tap Approve or Reject.",
    "card_tier_b": "Confirm it's you to decide: {url}",
    "card_tier_c": "Open EximFlow to decide.",
    "card_paused": "Phone approvals are paused after a number change. Open EximFlow to decide.",
    # Replies to a tapped button.
    "reply_approved": "Approved: {summary}",
    "reply_rejected": "Rejected: {summary}",
    "reply_expired": "This button has expired. Open EximFlow to decide.",
    "reply_used": "This button was already used. Open EximFlow to see the approval.",
    "reply_invalid": "This button can't be used. Open EximFlow to decide.",
    "reply_decided": "This approval was already decided. Open EximFlow to see it.",
    "reply_not_allowed": "This approval can't be decided from the phone. Open EximFlow to decide.",
    "reply_failed": "We couldn't decide this from the phone. Open EximFlow to decide.",
    "reject_reason": "Rejected from WhatsApp",
    # Step-up (web).
    "not_phone_eligible": "This approval can't be decided from the phone. Open it in EximFlow.",
    "step_up_required": "Confirm it's you with your second factor, then decide again.",
    "token_invalid": "This link has expired or was already used. Ask for a new one.",
    "reason_required": "Give a reason to reject.",
    # Audit lines.
    "audit_decided": "Decided {summary} from WhatsApp",
    "audit_step_up": "Decided {summary} through a step-up link",
    "audit_refused": "Refused a phone approval token for {summary} ({reason})",
}


from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
