"""Owner channel on WhatsApp (#124, ADR 0210 §7): the fixed values of linking, alert routing and
the inbound webhook. Pure data (stdlib only).

What a member can choose to get on WhatsApp is a short list of *alert kinds* (`OwnerAlertKind`),
each covering one or more in-app notification kinds (`ALERT_KIND_FOR`). `member_channel_prefs.
kinds` stores alert kinds; it starts empty, so nothing is sent until the member opts in.
"""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from typing import Final


class OwnerAlertKind(StrEnum):
    """What a member may choose to receive on WhatsApp."""

    APPROVAL_WAITING = "approval_waiting"
    DEADLINE_ALERT = "deadline_alert"
    # Held threads come with the owner Purser (AG3.4); the choice is stored now and nothing maps
    # to it yet.
    HELD_THREAD = "held_thread"
    DEMOTION = "demotion"
    DIGEST = "digest"


# In-app notification kind (`NotificationKind` value) -> the WhatsApp alert kind that carries it.
ALERT_KIND_FOR: Final[dict[str, OwnerAlertKind]] = {
    "approval_waiting": OwnerAlertKind.APPROVAL_WAITING,
    "cutoff_near": OwnerAlertKind.DEADLINE_ALERT,
    "payment_overdue": OwnerAlertKind.DEADLINE_ALERT,
    "expiry_reminder": OwnerAlertKind.DEADLINE_ALERT,
    "automation_demoted": OwnerAlertKind.DEMOTION,
    "autonomy_digest": OwnerAlertKind.DIGEST,
}

# The outbox kind of every message EximFlow sends to a member's own WhatsApp (hard rule 4).
OWNER_WHATSAPP_SEND_KIND: Final = "owner_whatsapp.send"
# `outbox.subject_type` of those items: the member's `user_channels` row.
OWNER_WHATSAPP_SUBJECT: Final = "user_channel"
# Timer that releases an alert held for the member's quiet hours (AC3).
QUIET_RELEASE_TIMER: Final = "owner_whatsapp.quiet_release"
# Celery task that copies an inbound media file to object storage.
MEDIA_COPY_TASK: Final = "eximflow.owner_whatsapp.copy_media"
# --- #1102 owner voice notes: Celery task that stores an audio message as a voice note.
OWNER_VOICE_NOTE_TASK: Final = "eximflow.owner_whatsapp.store_voice_note"


class OwnerWhatsAppPurpose(StrEnum):
    """Why an `owner_whatsapp.send` item exists (payload `purpose`)."""

    LINK_CODE = "link_code"
    ALERT = "alert"
    # --- #125 phone approvals: the answer to a tapped approval button.
    REPLY = "reply"


class OwnerTemplate(StrEnum):
    """Message templates registered with the provider (names as the provider knows them).

    TODO(verify): the final template names and body variables once the vendor templates are
    approved (ADR 0210 §14 item 2)."""

    LINK_CODE = "link_code"
    ALERT = "owner_alert"
    # --- #125 phone approvals: summary, amount, recipient, record ref, what to do; quick-reply
    # buttons in tier A.
    APPROVAL_CARD = "approval_card"


# Linking (contract of #124).
LINK_CODE_DIGITS: Final = 6
LINK_CODE_TTL: Final = timedelta(minutes=10)
LINK_CODE_MAX_ATTEMPTS: Final = 5
LINK_REQUESTS_PER_HOUR: Final = 5
LINK_REQUEST_WINDOW_S: Final = 3600
# WhatsApp's customer service window: free text only within 24 hours of the member's last
# message; templates outside it.
SERVICE_WINDOW: Final = timedelta(hours=24)
# Media URLs from the provider expire (about 5 minutes): the copy task runs straight away.
MEDIA_URL_LIFETIME: Final = timedelta(minutes=5)
# Longest alert text sent inside the service window.
ALERT_TEXT_MAX: Final = 1000


class InboundKind(StrEnum):
    TEXT = "text"
    MEDIA = "media"
    BUTTON = "button"
    OTHER = "other"
