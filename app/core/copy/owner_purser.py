"""#130 Purser on the owner's WhatsApp and the daily brief: replies, notices and brief lines."""

from __future__ import annotations

from typing import Final

from app.core.copy.ai_runs_api import AI_RUN_TASK_SUMMARIES
from app.core.copy.base import TIMER_KIND_LABELS

OWNER_PURSER: Final[dict[str, str]] = {
    "conversation_title": "WhatsApp",
    # Sent at most once a day per number while answers can't be given.
    "ai_off": (
        "AI answers are off for your workspace. Alerts and your daily brief still come here; "
        "open EximFlow to look things up."
    ),
    "role_off": (
        "AI answers aren't turned on for your role. Alerts and your daily brief still come "
        "here; open EximFlow to look things up."
    ),
    "no_answer": "I couldn't answer that just now. Try again, or open EximFlow.",
    "link_line": "{label}: {url}",
    # Template parameter 1 of an answer sent outside WhatsApp's 24-hour window.
    "reply_title": "Answer from EximFlow AI",
    # The daily brief (facts are computed by code; a model may only re-word them).
    "brief_title": "Your daily brief",
    "brief_title_named": "Your daily brief: {workspace}",
    "brief_greeting": "Good morning.",
    "brief_text": "{greeting} {body}",
    "brief_text_named": "{greeting} {workspace}: {body}",
    "brief_separator": " · ",
    "brief_nothing": "Nothing needs you today.",
    "fact_approvals_one": "1 approval waits for you",
    "fact_approvals": "{count} approvals wait for you",
    "fact_at_risk_one": "1 shipment at risk ({refs})",
    "fact_at_risk": "{count} shipments at risk ({refs})",
    "fact_overdue_money": "{amounts} overdue 60+ days",
    "fact_overdue_one": "1 invoice overdue 60+ days",
    "fact_overdue": "{count} invoices overdue 60+ days",
}

AI_RUN_TASK_SUMMARIES["brief_wording"] = "Worded the daily brief"
TIMER_KIND_LABELS.update({"owner_whatsapp.daily_brief": "the daily brief on WhatsApp"})


from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
