"""Member WhatsApp forwards (#659): the pure parts. The 60-second grouping rule, the mapping of an
inbound event to an inbox message (a forward has no sender), file names, and the refusal rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.clients.owner_whatsapp.base import InboundEvent, InboundMedia
from app.core.constants import Role
from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.core.owner_whatsapp_constants import InboundKind
from app.repositories.member_whatsapp import RecentThread
from app.repositories.records import Member
from app.services.member_whatsapp.forwards import (
    ForwardRefusal,
    LinkView,
    MediaFile,
    is_message,
    link_refusal,
    mask_number,
    media_filename,
    member_refusal,
    thread_key_for,
    to_normalized,
)

USER = uuid.UUID("01890000-0000-7000-8000-000000000659")
NUMBER = "+971501234567"
AT = datetime(2026, 12, 11, 9, 14, 5, tzinfo=UTC)


def _event(**extra: object) -> InboundEvent:
    data: dict[str, object] = {
        "provider_message_id": "wamid.HBgM0001",
        "from_number": NUMBER,
        "kind": InboundKind.TEXT,
        "received_at": AT,
        "text": "Please check EXP-0107",
    }
    data.update(extra)
    return InboundEvent.model_validate(data)


def test_thread_key_60s_rule() -> None:
    new_key = f"member:{USER}:wamid.2"
    assert thread_key_for(USER, "wamid.2", None, AT) == new_key
    recent = RecentThread(uuid.uuid4(), f"member:{USER}:wamid.1", AT)
    for gap in (0, 20, 59, 60):
        assert thread_key_for(USER, "wamid.2", recent, AT + timedelta(seconds=gap)) == (
            recent.external_thread_id
        ), gap
    for gap in (61, 3600):
        assert thread_key_for(USER, "wamid.2", recent, AT + timedelta(seconds=gap)) == new_key
    long_id = "w" * 300
    assert len(thread_key_for(USER, long_id, None, AT)) == 255


def test_own_text_maps_with_the_member_as_sender() -> None:
    msg = to_normalized(
        _event(),
        user_id=USER,
        member_number=NUMBER,
        member_name="Asha Synthetic",
        thread_key="member:k",
        media=None,
    )
    assert msg.provider is IntegrationProvider.WHATSAPP
    assert msg.channel is ThreadChannel.WHATSAPP_MEMBER
    assert (msg.provider_message_id, msg.external_thread_id) == ("wamid.HBgM0001", "member:k")
    assert (msg.from_address, msg.from_name) == (NUMBER, "Asha Synthetic")
    assert (msg.is_forwarded, msg.forwarded_by, msg.original_from) == (False, None, None)
    assert (msg.subject, msg.html, msg.to, msg.cc) == (None, None, (), ())
    assert msg.text == "Please check EXP-0107"
    assert msg.sent_at == AT
    assert msg.sent_by_user_id == USER
    assert msg.attachments == ()


def test_forward_has_no_sender_and_carries_media() -> None:
    event = _event(
        kind=InboundKind.MEDIA,
        text=None,
        caption="BL draft EXP-0107",
        forwarded=True,
        media=InboundMedia(media_id="media-881", mime_type="application/pdf"),
        received_at=datetime(2026, 12, 11, 13, 44, 5, tzinfo=timezone(timedelta(hours=4))),
    )
    media = MediaFile("BL.pdf", "application/pdf", "media-881", b"%PDF", 4)
    msg = to_normalized(
        event,
        user_id=USER,
        member_number=NUMBER,
        member_name="Asha Synthetic",
        thread_key="member:k",
        media=media,
    )
    assert (msg.from_address, msg.from_name) == (None, None)
    assert (msg.is_forwarded, msg.forwarded_by, msg.original_from) == (True, NUMBER, None)
    assert msg.text == "BL draft EXP-0107"
    assert msg.sent_at == datetime(2026, 12, 11, 9, 44, 5, tzinfo=UTC)
    assert msg.sent_at is not None
    assert msg.sent_at.tzinfo is UTC
    [ref] = msg.attachments
    assert (ref.filename, ref.mime_type, ref.size, ref.provider_ref, ref.content) == (
        "BL.pdf",
        "application/pdf",
        4,
        "media-881",
        b"%PDF",
    )


def test_media_file_names() -> None:
    assert media_filename("wamid.HBgM0001", "audio/ogg; codecs=opus", None) == (
        "whatsapp-amidHBgM0001.ogg"  # the last 12 letters and digits
    )
    assert media_filename("wamid.1", "application/zip", "") == "whatsapp-wamid1.zip"
    assert media_filename("wamid.1", "text/plain", None).endswith(".txt")
    assert media_filename("wamid.1", "application/x-unknown-thing", None).endswith(".bin")
    assert media_filename("wamid.1", "application/pdf", " BL_DRAFT.pdf ") == "BL_DRAFT.pdf"


def test_only_messages_count() -> None:
    assert is_message(_event())
    assert is_message(
        _event(
            kind=InboundKind.MEDIA,
            text=None,
            media=InboundMedia(media_id="m", mime_type="image/jpeg"),
        )
    )
    assert not is_message(_event(kind=InboundKind.BUTTON, text=None, button_id="tok"))
    assert not is_message(_event(kind=InboundKind.OTHER, text="sticker"))
    assert not is_message(_event(text="   "))
    assert not is_message(_event(text=None, caption="   "))
    assert is_message(_event(text=None, caption=" EXP-0107 "))
    assert not is_message(_event(kind=InboundKind.MEDIA, text=None))


def test_mask_number_keeps_last_four() -> None:
    assert mask_number(NUMBER) == "***4567"
    assert NUMBER not in mask_number(NUMBER)


def test_refusal_rules() -> None:
    now = AT
    tenant = uuid.uuid4()
    assert link_refusal(None, now) is ForwardRefusal.UNKNOWN_NUMBER
    later = now + timedelta(days=1)
    assert link_refusal(LinkView(USER, tenant, later), now) is ForwardRefusal.SUSPENDED
    assert link_refusal(LinkView(USER, tenant, now - timedelta(seconds=1)), now) is None
    assert link_refusal(LinkView(USER, None, None), now) is ForwardRefusal.NO_ACTIVE_WORKSPACE

    def member(role: Role) -> Member:
        return Member(USER, role, "a@example.test", "A", None)

    assert member_refusal(held=True, member=member(Role.OWNER)) is ForwardRefusal.WORKSPACE_HELD
    assert member_refusal(held=False, member=None) is ForwardRefusal.NOT_A_MEMBER
    assert member_refusal(held=False, member=member(Role.VIEWER)) is ForwardRefusal.NOT_ALLOWED
    assert member_refusal(held=False, member=member(Role.FINANCE)) is ForwardRefusal.NOT_ALLOWED
    for role in (Role.OWNER, Role.SALES, Role.OPERATIONS):
        assert member_refusal(held=False, member=member(role)) is None


@pytest.mark.parametrize("value", list(ForwardRefusal))
def test_refusal_values_are_stable(value: ForwardRefusal) -> None:
    assert value.value in {
        "unknown_number",
        "suspended",
        "no_active_workspace",
        "not_a_member",
        "not_allowed",
        "workspace_held",
        "unsupported",
    }
