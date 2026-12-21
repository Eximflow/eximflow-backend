"""Voice notes service checks that run before the database (#127): the audio type comes from the
bytes, the size, length and virus-scan limits, and the transcription job's switches (AI off and
no speech vendor configured mean no model and no speech call). The flows on a real database are
in `tests/integration/voice/`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from app.clients.queue.fake import FakeTaskQueue
from app.clients.scanning.fake import MARKER, FakeScanner
from app.clients.storage.fake import FakeStorage
from app.core.ai_features import AIFeature, AIMode
from app.core.exceptions import (
    BadRequestError,
    FileRejectedError,
    PayloadTooLargeError,
    UnprocessableError,
    UnsupportedMediaTypeError,
)
from app.core.owner_channel_constants import VoiceNoteOrigin, VoiceNoteStatus
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.schemas.voice_note import VoiceNoteUpload
from app.services.ai_feature_service import AIFeatureGate
from app.services.voice_service import (
    MAX_BYTES,
    IncomingVoiceNote,
    ProcessOutcome,
    UploadedAudio,
    VoiceNoteService,
    VoiceProcessor,
    VoiceSettings,
    _Snapshot,
    party_note_message,
    sniff_audio,
    store_incoming_note,
    transcribing_is_stale,
)
from tests.voice_support import M4A, MP3, OGG, PDF, WAV, WEBM, voice_harness


@pytest.mark.parametrize(
    ("data", "mime"),
    [
        (OGG, "audio/ogg"),
        (M4A, "audio/mp4"),
        (MP3, "audio/mpeg"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 10, "audio/mpeg"),
        (WAV, "audio/wav"),
        (WEBM, "audio/webm"),
        (PDF, None),
        (b"<html>", None),
        (b"", None),
    ],
)
def test_audio_type_comes_from_the_bytes(data: bytes, mime: str | None) -> None:
    assert sniff_audio(data) == mime


class _Modes:
    def __init__(self, mode: AIMode = AIMode.ON) -> None:
        self.value = mode

    async def mode(self, *args: Any) -> AIMode:
        return self.value


def service(ctx: TenantContext) -> tuple[VoiceNoteService, FakeStorage, FakeScanner]:
    storage, scanner = FakeStorage(), FakeScanner()
    # Every check below fails before a repository is touched.
    svc = VoiceNoteService(
        ctx,
        cast(Any, object()),
        cast(Any, object()),
        cast(Any, object()),
        storage,
        scanner,
        FakeTaskQueue(),
        _Modes(),
        VoiceSettings(signed_url_ttl=timedelta(minutes=5)),
        cast(Any, object()),
    )
    return svc, storage, scanner


def meta(seconds: str = "42", **kw: Any) -> VoiceNoteUpload:
    return VoiceNoteUpload(duration_seconds=Decimal(seconds), **kw)


async def test_empty_recording_is_refused(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a)
    with pytest.raises(BadRequestError):
        await svc.upload(UploadedAudio("a.ogg", "audio/ogg", b""), meta())


async def test_over_25_mb_is_413(tenant_a: TenantContext) -> None:
    svc, storage, _ = service(tenant_a)
    big = OGG + b"\x00" * (MAX_BYTES - len(OGG) + 1)
    with pytest.raises(PayloadTooLargeError) as err:
        await svc.upload(UploadedAudio("a.ogg", "audio/ogg", big), meta())
    assert err.value.details == {"code": "voice_note_too_large", "limit_bytes": MAX_BYTES}
    assert storage.objects == {}


async def test_a_pdf_named_like_audio_is_415(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a)
    with pytest.raises(UnsupportedMediaTypeError) as err:
        await svc.upload(UploadedAudio("note.ogg", "audio/ogg", PDF), meta())
    assert (err.value.details or {})["code"] == "voice_note_unsupported_type"


@pytest.mark.parametrize(
    ("seconds", "code"),
    [("1200.1", "voice_note_too_long"), ("0", "voice_note_duration_invalid")],
)
async def test_length_outside_0_to_20_minutes_is_422(
    tenant_a: TenantContext, seconds: str, code: str
) -> None:
    svc, _, _ = service(tenant_a)
    with pytest.raises(UnprocessableError) as err:
        await svc.upload(UploadedAudio("a.ogg", None, OGG), meta(seconds))
    assert (err.value.details or {})["code"] == code


async def test_half_a_subject_is_422(tenant_a: TenantContext) -> None:
    svc, _, _ = service(tenant_a)
    with pytest.raises(UnprocessableError):
        await svc.upload(UploadedAudio("a.ogg", None, OGG), meta(subject_type=SubjectType.PARTY))


async def test_virus_scan_rejects_before_anything_is_stored(tenant_a: TenantContext) -> None:
    svc, storage, scanner = service(tenant_a)
    with pytest.raises(FileRejectedError):
        await svc.upload(UploadedAudio("a.ogg", None, OGG + MARKER), meta())
    assert scanner.scanned == ["a.ogg"]
    assert storage.objects == {}


# ---------------------------------------------------------------- the transcription job


def snapshot(**kw: Any) -> _Snapshot:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "origin": VoiceNoteOrigin.UPLOAD.value,
        "status": VoiceNoteStatus.STORED.value,
        "archived": False,
        "object_key": "voice-notes/x.ogg",
        "mime_type": "audio/ogg",
        "duration_seconds": Decimal("4.8"),
        "language": None,
        "subject_type": None,
        "subject_id": None,
        "party_id": None,
        "untrusted": False,
    }
    base.update(kw)
    return _Snapshot(**base)


def processor(
    mode: AIMode, *, with_transcribe: bool = True, note: _Snapshot | None = None
) -> tuple[VoiceProcessor, Any]:
    h = voice_harness(with_transcribe=with_transcribe)
    proc = VoiceProcessor(
        cast(Any, None), h.router, FakeStorage(), cast(AIFeatureGate, _Modes(mode))
    )
    snap = note or snapshot()

    async def load(ctx: TenantContext, note_id: uuid.UUID) -> _Snapshot:
        return snap

    proc._load = load  # type: ignore[method-assign]
    return proc, h


async def test_ai_off_job_makes_no_model_or_speech_call(tenant_a: TenantContext) -> None:
    proc, h = processor(AIMode.OFF)
    assert await proc.process(tenant_a, uuid.uuid4()) is ProcessOutcome.OFF
    assert h.model_calls() == h.speech_calls() == 0


async def test_without_a_speech_vendor_the_note_stays_stored(tenant_a: TenantContext) -> None:
    proc, h = processor(AIMode.ON, with_transcribe=False)
    assert await proc.process(tenant_a, uuid.uuid4()) is ProcessOutcome.NOT_CONFIGURED
    assert h.model_calls() == h.speech_calls() == 0


@pytest.mark.parametrize(
    "note",
    [
        # A transcribed party note: never read for suggestions (the DB resume path is covered
        # by the integration tests).
        snapshot(
            status=VoiceNoteStatus.TRANSCRIBED.value,
            origin=VoiceNoteOrigin.PARTY_WHATSAPP.value,
            untrusted=True,
        ),
        snapshot(archived=True),
    ],
    ids=["transcribed_party_note", "archived"],
)
async def test_redelivered_or_archived_notes_are_skipped(
    tenant_a: TenantContext, note: _Snapshot
) -> None:
    proc, h = processor(AIMode.ON, note=note)
    assert await proc.process(tenant_a, note.id) is ProcessOutcome.SKIPPED
    assert h.model_calls() == h.speech_calls() == 0


def test_party_note_enters_the_inbox_as_an_untrusted_whatsapp_message() -> None:
    note_id, party_id = uuid.uuid4(), uuid.uuid4()
    msg = party_note_message(note_id, "new account", sender="+971500000001", party_id=party_id)
    assert msg.provider_message_id == f"voice-note:{note_id}"
    assert msg.channel.value == msg.provider.value == "whatsapp"
    assert msg.text == "new account"
    assert msg.html is None
    assert msg.from_address == msg.external_thread_id == "+971500000001"
    assert party_note_message(note_id, "x", sender=None, party_id=party_id).external_thread_id == (
        f"voice-party:{party_id}"
    )


@pytest.mark.parametrize(
    ("note", "error"),
    [
        (IncomingVoiceNote(OGG, Decimal(5), VoiceNoteOrigin.UPLOAD), ValueError),
        (IncomingVoiceNote(OGG, Decimal(5), VoiceNoteOrigin.PARTY_WHATSAPP), ValueError),
        (
            IncomingVoiceNote(PDF, Decimal(5), VoiceNoteOrigin.OWNER_WHATSAPP),
            UnsupportedMediaTypeError,
        ),
        (
            IncomingVoiceNote(OGG, Decimal(1201), VoiceNoteOrigin.OWNER_WHATSAPP),
            UnprocessableError,
        ),
        (
            IncomingVoiceNote(OGG + MARKER, Decimal(5), VoiceNoteOrigin.OWNER_WHATSAPP),
            FileRejectedError,
        ),
    ],
)
@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_whatsapp_notes_are_checked_like_uploads(
    tenant_a: TenantContext, note: IncomingVoiceNote, error: type[Exception]
) -> None:
    storage = FakeStorage()
    with pytest.raises(error):
        await store_incoming_note(
            tenant_a,
            cast(Any, None),
            storage,
            FakeScanner(),
            FakeTaskQueue(),
            cast(AIFeatureGate, _Modes()),
            note,
        )
    assert storage.objects == {}


def test_feature_is_voice_notes() -> None:
    assert AIFeature.VOICE_NOTES.value == "voice_notes"


def test_transcribing_goes_stale_after_15_minutes() -> None:
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert not transcribing_is_stale(now - timedelta(minutes=14, seconds=59), now)
    assert transcribing_is_stale(now - timedelta(minutes=15), now)
