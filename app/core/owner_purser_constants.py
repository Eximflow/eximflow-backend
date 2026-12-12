"""Purser on the owner's WhatsApp and the daily brief (#130, AG3.4): fixed values. Pure data.

The conversation a member's WhatsApp messages go to is bound to their linked number: its id is
derived from the workspace and the `user_channels` row (`bound_conversation_id`), so there is at
most one per member-channel without a new column, and a new number starts a new conversation.
"""

from __future__ import annotations

import uuid
from typing import Final

# Celery tasks (queue `ai_fast`): answer one WhatsApp question; build and queue one daily brief.
OWNER_PURSER_TASK: Final = "eximflow.owner_purser.answer"
DAILY_BRIEF_TASK: Final = "eximflow.owner_purser.daily_brief"
# Timer per member: the next daily brief is due (rescheduled for the next day when it fires).
DAILY_BRIEF_TIMER: Final = "owner_whatsapp.daily_brief"
# The AI task that may re-word the brief's code-computed facts (`tasks.yaml`).
BRIEF_WORDING_TASK: Final = "brief_wording"
# Local wall-clock hour of the brief (member's time zone; pushed past their quiet hours).
BRIEF_HOUR: Final = 8
# Longest answer prose on WhatsApp; record links follow it.
ANSWER_MAX_CHARS: Final = 600
# At most this many record links under an answer.
ANSWER_MAX_LINKS: Final = 5
# The in-app notification kind recorded on a brief's outbox item (no in-app notification).
BRIEF_NOTIFICATION_KIND: Final = "daily_brief"

_NAMESPACE: Final = uuid.UUID("6f1c2a7e-5d1b-4c39-9b0e-130a0f0e5a11")


def bound_conversation_id(tenant_id: uuid.UUID, user_channel_id: uuid.UUID) -> uuid.UUID:
    """The id of the one Purser conversation bound to a member's linked number in a workspace."""
    return uuid.uuid5(_NAMESPACE, f"owner-whatsapp:{tenant_id}:{user_channel_id}")
