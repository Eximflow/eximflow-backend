"""#1102: the duration the webhook cannot tell us is read from the file or estimated."""

from __future__ import annotations

import struct
from datetime import UTC, datetime
from decimal import Decimal

from app.clients.owner_whatsapp.base import InboundEvent
from app.services.owner_channel_inbound import is_audio
from app.services.owner_voice_notes import estimate_duration_seconds, voice_marker_key
from app.services.voice_service import MAX_SECONDS


def _ogg(granule: int) -> bytes:
    page = b"OggS" + b"\x00\x04" + struct.pack("<q", granule) + b"\x00" * 16
    return b"OggS" + b"\x00" * 100 + page


def test_ogg_duration_comes_from_the_last_page() -> None:
    assert estimate_duration_seconds(_ogg(48_000 * 12)) == Decimal("12.0")


def test_other_audio_is_estimated_and_bounded() -> None:
    assert estimate_duration_seconds(b"ID3" + b"\x00" * 160_000) == Decimal("10.0")
    assert estimate_duration_seconds(b"ID3") == Decimal("0.1")
    assert estimate_duration_seconds(b"ID3" + b"\x00" * 40_000_000) == MAX_SECONDS
    assert estimate_duration_seconds(_ogg(0)) > 0


def test_marker_key_is_stable_and_hides_the_id() -> None:
    assert voice_marker_key("wamid.X") == voice_marker_key("wamid.X")
    assert "wamid" not in voice_marker_key("wamid.X")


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
