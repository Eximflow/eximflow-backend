"""#1102: the duration the webhook cannot tell us is read from the file or estimated."""

from __future__ import annotations

import struct
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from app.clients.owner_whatsapp.base import InboundEvent
from app.services.owner_channel_inbound import is_audio
from app.services.owner_voice_notes import estimate_duration_seconds, voice_note_id
from app.services.voice_service import MAX_SECONDS


def _ogg(granule: int) -> bytes:
    page = b"OggS" + b"\x00\x04" + struct.pack("<q", granule) + b"\x00" * 16
    return b"OggS" + b"\x00" * (granule // 48_000 * 400) + page


def test_ogg_duration_comes_from_the_last_page() -> None:
    assert estimate_duration_seconds(_ogg(48_000 * 12)) == Decimal("12.0")


def test_other_audio_is_estimated_with_a_floor_and_no_cap() -> None:
    assert estimate_duration_seconds(b"ID3" + b"\x00" * 160_000) == Decimal("10.0")
    assert estimate_duration_seconds(b"ID3") == Decimal("0.1")
    # Over the limit: not capped, so store_incoming_note refuses it as too long.
    assert estimate_duration_seconds(b"ID3" + b"\x00" * 24_000_000) > MAX_SECONDS
    assert estimate_duration_seconds(_ogg(0)) > 0


def test_a_long_ogg_is_not_capped() -> None:
    big = b"OggS" + b"\x00" * 2_000_000 + _page(48_000 * 7200)
    assert estimate_duration_seconds(big) == Decimal("7200.0")


def _page(granule: int) -> bytes:
    return b"OggS" + b"\x00\x04" + struct.pack("<q", granule) + b"\x00" * 16


def test_oggs_inside_the_audio_is_not_a_page() -> None:
    # The real last page says 12 s; "OggS" bytes (version != 0) sit after it in the payload.
    data = b"OggS" + b"\x00" * 6000 + _page(48_000 * 12) + b"xx OggS\x01 junk" + b"\x00" * 40
    assert estimate_duration_seconds(data) == Decimal("12.0")


def test_an_implausible_granule_falls_back_to_the_size() -> None:
    data = b"OggS" + b"\x00" * 16_000 + _page(48_000 * 10**6)
    assert estimate_duration_seconds(data) < Decimal(5)


def test_note_id_is_derived_from_the_message_id() -> None:
    t = uuid.uuid4()
    assert voice_note_id(t, "wamid.X") == voice_note_id(t, "wamid.X")
    assert voice_note_id(t, "wamid.X") != voice_note_id(t, "wamid.Y")
    assert voice_note_id(t, "wamid.X") != voice_note_id(uuid.uuid4(), "wamid.X")


def _event(kind: str, mime: str | None) -> InboundEvent:
    return InboundEvent.model_validate(
        {
            "provider_message_id": "m",
            "from_number": "+919800000001",
            "kind": kind,
            "received_at": datetime(2026, 12, 12, tzinfo=UTC),
            "media": {"media_id": "x", "mime_type": mime} if mime else None,
        }
    )


def test_only_audio_media_counts() -> None:
    assert is_audio(_event("media", "audio/ogg; codecs=opus"))
    assert not is_audio(_event("media", "application/pdf"))
    assert not is_audio(_event("text", None))
