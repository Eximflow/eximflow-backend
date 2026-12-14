"""Reply channel and requirement source per thread channel (#659): only a party's own WhatsApp
conversation is answered on WhatsApp; a member's WhatsApp forward is answered by email."""

from __future__ import annotations

import pytest

from app.core.constants import Channel
from app.core.integration_constants import ThreadChannel
from app.core.order_constants import RequirementSource
from app.services.intake.channels import reply_channel, requirement_source


def test_ac3_member_threads_reply_by_email() -> None:
    member = ThreadChannel.WHATSAPP_MEMBER.value
    assert member == "whatsapp_member"
    assert reply_channel(member) is Channel.EMAIL
    assert requirement_source(member) is RequirementSource.WHATSAPP


@pytest.mark.parametrize(
    ("thread_channel", "reply", "source"),
    [
        ("email", Channel.EMAIL, RequirementSource.EMAIL),
        ("whatsapp", Channel.WHATSAPP, RequirementSource.WHATSAPP),
        ("a2a", Channel.EMAIL, RequirementSource.EMAIL),
    ],
)
def test_email_and_whatsapp_unchanged(
    thread_channel: str, reply: Channel, source: RequirementSource
) -> None:
    assert reply_channel(thread_channel) is reply
    assert requirement_source(thread_channel) is source
