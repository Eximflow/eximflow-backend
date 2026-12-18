"""#82 collections desk (ADR 0456 "Collections desk (#82)")

Moved from `app/core/copy.py` by #799; unchanged."""

from __future__ import annotations

from typing import Final

# One line of the plan per rule code (Next steps on the invoice; the manual twin). Amounts are
# exact, formatted to the currency's minor unit.
DESK_COLLECTIONS_ITEMS: Final[dict[str, str]] = {
    "invoice_due_soon": "Invoice {invoice}: {amount} due on {date}",
    "invoice_overdue": "Invoice {invoice}: {amount} open, {bucket}",
    "payment_advice_unmatched": "Payment of {amount} from the buyer ({date}) not matched yet",
    "short_payment": "Received {received} of {total}: {short} short (likely bank charges)",
    "advance_unapplied": "Advance of {amount} from the buyer not applied to {invoice} yet",
    "proceeds_deadline": "Invoice {invoice}: export proceeds to be realised by {date}",
    "proceeds_deadline_open": "Invoice {invoice}: export proceeds to be realised",
    "incentive_blocker": "{programme} incentive claim blocked: {blockers}",
    "lc_maturity": "Bill {ref} under the LC matures on {date}: {amount}",
    "complaint_open": "Complaint {ref} open: payment reminders paused",
}
# Payment reminders to the buyer, one template per stage of the ladder (the ageing bucket).
DESK_COLLECTIONS_REMINDERS: Final[dict[str, dict[str, str]]] = {
    "due_soon": {
        "subject": "Invoice {invoice} is due on {due}",
        "body": (
            "Dear {greeting},\n\nThe balance of {amount} on invoice {invoice} is due on "
            "{due}. If payment is already on its way, thank you.\n\nKind regards"
        ),
    },
    "1_30": {
        "subject": "Reminder: invoice {invoice} ({amount})",
        "body": (
            "Dear {greeting},\n\nThe balance of {amount} on invoice {invoice}, due on {due}, "
            "is still open ({days} days past due). Could you let us know when we can expect "
            "payment? If it has already been sent, please share the bank reference.\n\n"
            "Kind regards"
        ),
    },
    "31_60": {
        "subject": "Overdue: invoice {invoice} ({amount}), {days} days past due",
        "body": (
            "Dear {greeting},\n\nThe balance of {amount} on invoice {invoice} was due on {due} and is now "
            "{days} days overdue. Please arrange payment this week and send us the remittance "
            "details.\n\nRegards"
        ),
    },
    "61_90": {
        "subject": "Payment reminder: invoice {invoice} ({amount}) is {days} days overdue",
        "body": (
            "Dear {greeting},\n\nThe balance of {amount} on invoice {invoice}, due on {due}, "
            "is {days} days overdue. Please pay this balance or let us know when to expect payment."
            "\n\nRegards"
        ),
    },
    "90_plus": {
        "subject": "Final reminder: invoice {invoice} ({amount}) is {days} days overdue",
        "body": (
            "Dear {greeting},\n\nThe balance of {amount} on invoice {invoice}, "
            "due on {due}, is {days} days overdue. Please settle it within 7 days or "
            "contact us to agree a date.\n\nRegards"
        ),
    },
}
# What each candidate does ("does" for the selector, the next action on Next steps), the tasks it
# asks a person to do, and the messages it proposes (our own templates; values from records).
DESK_COLLECTIONS: Final[dict[str, str]] = {
    "no_invoice_number": "(draft)",
    "no_ref": "(no reference)",
    "no_blocker": "see the claim",
    "no_buyer": "the buyer",
    "no_bank": "the bank",
    # Candidate labels.
    "remind_buyer": "Send a payment reminder to {buyer} for invoice {invoice}",
    "wait_reminder": "Hold payment reminders for invoice {invoice} while a complaint is open",
    "wait_complaint": "Wait until the complaint is resolved",
    "ask_chase": "Ask a person to chase payment of invoice {invoice}",
    "ask_short": "Book {amount} {currency} as bank charges or ask the buyer",
    "message_short": "Ask {buyer} about the short payment",
    "ask_match": "Ask a person to match the payment to an invoice",
    "ask_advance": "Ask a person to apply the advance",
    "ask_realise": "Ask a person to record the realisation of the proceeds",
    "ask_incentive": "Ask a person to clear the incentive claim's blockers",
    "wait_maturity": "Wait until bill {ref} matures",
    "ask_maturity": "Ask a person to follow up bill {ref} with the bank",
    "message_bank": "Ask {bank} about the proceeds of bill {ref}",
    # Task titles and details (a person's to-do on the invoice).
    "task_chase": "Chase {buyer} for payment of invoice {invoice}",
    "task_short": "Book {amount} short on invoice {invoice} as bank charges or ask the buyer",
    "task_short_detail": "The difference is within the bank-charges tolerance of the payment "
    "settings. Book it as bank charges on the payment's allocation, or ask the buyer to pay it.",
    "task_match": "Match the payment of {amount} from the buyer (invoice {invoice} is open)",
    "task_advance": "Apply the advance of {amount} to invoice {invoice} if it belongs to it",
    "task_realise": "Record the realisation of the proceeds of invoice {invoice} (due {date})",
    "task_incentive": "Clear the blockers: {title}",
    "task_maturity": "Follow up bill {ref} (invoice {invoice}) with the bank: it has matured",
    # Messages.
    "short_subject": "Invoice {invoice}: {short} short",
    "short_body": (
        "Dear {greeting},\n\nThank you for your payment of {received} against invoice {invoice}. "
        "It is {short} short of the invoice amount, probably bank charges deducted on the way. "
        "Could you confirm whether you will send the difference, or whether the charges were "
        "on your side?\n\nKind regards"
    ),
    "maturity_subject": "Bill {ref}: proceeds due on {date}",
    "maturity_body": (
        "Dear {greeting},\n\nBill {ref} for {amount} (our invoice {invoice}) matured on {date}. "
        "Please let us know when the proceeds will be credited to our account.\n\nKind regards"
    ),
    # Reasoning shown on the approval.
    "reminder_trigger": "Invoice {invoice} has {amount} open (due {due}).",
    "reminder_reasoning": "Next step on the reminder ladder: {stage}.",
    "reminder_if_approved": "A payment reminder goes to {buyer}'s contact from master data.",
    "short_trigger": "Received {received} against invoice {invoice}: {short} short.",
    "short_reasoning": "The difference is within the bank-charges tolerance; the buyer can "
    "confirm whether they will pay it.",
    "maturity_trigger": "Bill {ref} for {amount} matured on {date}; invoice {invoice} is unpaid.",
    "maturity_reasoning": "The proceeds of a matured bill are due from the bank.",
    "message_if_approved": "The message goes to {party}'s contact from master data.",
}
