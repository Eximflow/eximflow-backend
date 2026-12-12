"""Which channel a reply goes back on, and where a requirement came from, for a thread channel.
Pure (#659).

Only a party's own WhatsApp conversation is answered on WhatsApp. Everything else is answered by
email: a member's WhatsApp forward (`whatsapp_member`, ADR 0217) never goes back to the member's
number and never goes to the party on WhatsApp.
"""

from __future__ import annotations

from app.core.constants import Channel
from app.core.integration_constants import ThreadChannel
from app.core.order_constants import RequirementSource

_FROM_WHATSAPP = frozenset({ThreadChannel.WHATSAPP.value, ThreadChannel.WHATSAPP_MEMBER.value})


def reply_channel(thread_channel: str) -> Channel:
    """`whatsapp` -> WhatsApp; every other thread channel -> email."""
    return Channel.WHATSAPP if thread_channel == ThreadChannel.WHATSAPP.value else Channel.EMAIL


def requirement_source(thread_channel: str) -> RequirementSource:
    """`whatsapp` and `whatsapp_member` -> WhatsApp; every other thread channel -> email."""
    if thread_channel in _FROM_WHATSAPP:
        return RequirementSource.WHATSAPP
    return RequirementSource.EMAIL
