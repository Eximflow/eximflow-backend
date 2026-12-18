"""#138 AG4 wave base (ADR 0268): connected AI systems, booking requests, endpoint checks

Moved from `app/core/copy.py` by #799; unchanged."""

from __future__ import annotations

from app.core.copy.base import (
    ACTION_LABELS,
    AI_FEATURE_DESCRIPTIONS,
    AI_FEATURE_MANUAL,
    AI_FEATURE_NAMES,
    AUTOMATION_NAMES,
    SCAN_FINDING_LABELS,
)

AUTOMATION_NAMES.update({"external_agents": "Connected AI systems"})
AI_FEATURE_NAMES.update({"external_agents": "Connected AI systems"})
AI_FEATURE_DESCRIPTIONS.update(
    {
        "external_agents": (
            "Lets your own AI tools and your trading partners' AI systems read and draft work in "
            "EximFlow. Everything they draft waits in Approvals."
        ),
    }
)
AI_FEATURE_MANUAL.update(
    {"external_agents": "Use the web app or email the same party."}
)
ACTION_LABELS.update(
    {
        "submit_booking_request": "Send a booking request to the carrier",
        "verify_agent_endpoint": "Confirm a party's AI system address",
    }
)
SCAN_FINDING_LABELS.update(
    {
        "external_client_draft": "Drafted by an AI tool connected to your account: check it",
        "agent_channel": "Exchanged with a party's AI system: check it",
    }
)
