# ruff: noqa: F811
"""Owner WhatsApp voice notes (#1102) on the real database: an audio message from a linked number
becomes exactly one voice note (origin `owner_whatsapp`, recorded by the member), transcription is
queued only with the AI switch on, the `voice_note.transcribed` event queues Purser, and a
duplicate delivery or a redelivered task creates nothing new."""

from __future__ import annotations

import json
import struct
import uuid
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text, update

from app.clients.composio.fake import FakeComposioClient
from app.clients.owner_whatsapp.base import InboundEvent
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.queue.fake import FakeTaskQueue
from app.clients.scanning.fake import FakeScanner
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.ai_features import AIMode
from app.core.owner_purser_constants import OWNER_PURSER_TASK
from app.core.owner_whatsapp_constants import OWNER_VOICE_NOTE_TASK
from app.core.tenancy import TenantContext
from app.db.session import system_session, tenant_session
from app.models.owner_channel import UserChannel
from app.models.voice_note import VoiceNote
from app.repositories.ai_run import AIRunRepositories, ai_run_repositories
from app.services import owner_purser_service
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_run_service import AIRunService
from app.services.intake_service import IntakeService
from app.services.owner_voice_notes import store_owner_voice_note, voice_note_id
from app.services.voice_service import TRANSCRIBE_TASK, ProcessOutcome, VoiceProcessor
from tests.integration.conftest import Workspace
from tests.integration.owner_channel.test_owner_channel_api import (  # noqa: F401
    HOOK,
    _ctx,
    _linked,
    _message,
    app,
    owner_whatsapp,
    queue,
    storage,
)
from tests.voice_support import OGG, PDF, every_kind, transcript, voice_harness

pytestmark = pytest.mark.asyncio


class _Modes:
    def __init__(self, mode: AIMode) -> None:
        self.value = mode

    async def mode(self, *args: Any) -> AIMode:
        return self.value


def _audio(phone: str, message_id: str, media_id: str, mime: str = "audio/ogg") -> bytes:
    return json.dumps(
        {
            "messages": [
                _message(phone, message_id, type="media", media={"id": media_id, "mime_type": mime})
            ]
        }
    ).encode()


async def _post(client: httpx.AsyncClient, fake: FakeOwnerWhatsApp, body: bytes) -> str:
    r = await client.post(HOOK, content=body, headers=fake.signed_headers(body))
    assert r.status_code == 200, r.text
    return str(r.json()["status"])


async def _notes(ws: Workspace) -> list[VoiceNote]:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        return list((await s.execute(select(VoiceNote))).scalars())


async def _run_task(
    ws: Workspace,
    fake: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
    voice_queue: FakeTaskQueue,
    *,
    mode: AIMode = AIMode.ON,
) -> str:
    [task] = [t for t in queue.enqueued if t.task == OWNER_VOICE_NOTE_TASK][-1:]
    return await store_owner_voice_note(
        task.ctx,
        ws.sessions,
        port=fake,
        storage=storage,
        scanner=FakeScanner(),
        queue=voice_queue,
        features=_Modes(mode),  # type: ignore[arg-type]
        event=InboundEvent.model_validate(task.payload["event"]),
        membership_id=uuid.UUID(str(task.payload["membership_id"])),
    )


async def test_audio_from_a_linked_number_is_one_voice_note_and_queues_purser(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    owner_whatsapp.add_media(media_id, OGG, "audio/ogg")
    body = _audio(phone, f"wamid.{uuid.uuid4().hex}", media_id)

    assert await _post(client, owner_whatsapp, body) == "processed"
    # The same delivery again: nothing more is queued, nothing more is stored.
    assert await _post(client, owner_whatsapp, body) == "duplicate"
    assert len([t for t in queue.enqueued if t.task == OWNER_VOICE_NOTE_TASK]) == 1

    voice_queue = FakeTaskQueue()
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "stored"
    # A redelivered task is a no-op (idempotent on the provider message id).
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "duplicate"

    [note] = await _notes(ws)
    assert note.origin == "owner_whatsapp"
    assert note.status == "stored"
    assert note.untrusted is False
    assert note.recorded_by_membership_id is not None
    assert [t.task for t in voice_queue.enqueued] == [TRANSCRIBE_TASK]

    # Transcription runs; the transcribed event queues Purser's answer.
    purser_queue = FakeTaskQueue()
    owner_purser_service.install(queue=lambda: purser_queue)
    try:
        h = voice_harness(
            AIRunService(
                lambda c: _scope(c, ws)  # production gate: the workspace's switches
            )
        )
        h.speech.push("voice_transcribe", transcript())
        h.llm.push("voice_note_read", every_kind().json())
        processor = VoiceProcessor(
            ws.sessions,
            h.router,
            storage,
            AIFeatureGate.on(ws.sessions),
            intake=IntakeService(ws.sessions, storage=storage, composio=FakeComposioClient()),
            wait_s=0,
        )
        assert await processor.process(_ctx(ws), note.id) is ProcessOutcome.TRANSCRIBED
    finally:
        owner_purser_service.install()
    assert [t.payload for t in purser_queue.enqueued if t.task == OWNER_PURSER_TASK] == [
        {"voice_note_id": str(note.id)}
    ]
    assert len(await _notes(ws)) == 1


def _scope(ctx: TenantContext, ws: Workspace) -> AbstractAsyncContextManager[AIRunRepositories]:
    return ai_run_repositories(ctx, ws.sessions)


async def test_ai_switch_off_stores_the_note_without_transcribing(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    owner_whatsapp.add_media(media_id, OGG, "audio/ogg")
    await _post(client, owner_whatsapp, _audio(phone, f"wamid.{uuid.uuid4().hex}", media_id))
    voice_queue = FakeTaskQueue()
    assert (
        await _run_task(ws, owner_whatsapp, queue, storage, voice_queue, mode=AIMode.OFF)
        == "stored"
    )
    [note] = await _notes(ws)
    assert note.status == "stored"
    assert voice_queue.enqueued == []


async def test_files_that_are_not_audio_and_unlinked_numbers_create_no_note(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    # Declared audio but the bytes are a PDF: refused by the voice-note rules, nothing stored.
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    owner_whatsapp.add_media(media_id, PDF, "audio/ogg")
    await _post(client, owner_whatsapp, _audio(phone, f"wamid.{uuid.uuid4().hex}", media_id))
    assert await _run_task(ws, owner_whatsapp, queue, storage, FakeTaskQueue()) == "refused"
    # A declared PDF never reaches the voice-note task; an unlinked number neither.
    pdf_id = f"media-{uuid.uuid4().hex[:8]}"
    stranger = _audio("+919800000001", f"wamid.{uuid.uuid4().hex}", pdf_id)
    assert await _post(client, owner_whatsapp, stranger) == "ignored"
    doc = _audio(phone, f"wamid.{uuid.uuid4().hex}", pdf_id, mime="application/pdf")
    await _post(client, owner_whatsapp, doc)
    assert len([t for t in queue.enqueued if t.task == OWNER_VOICE_NOTE_TASK]) == 1
    assert await _notes(ws) == []


async def test_a_suspended_link_is_not_stored(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    async with system_session(ws.sessions) as s:
        await s.execute(
            update(UserChannel)
            .where(UserChannel.address == phone)
            .values(suspended_until=clock.now() + timedelta(hours=1))
        )
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    owner_whatsapp.add_media(media_id, OGG, "audio/ogg")
    await _post(client, owner_whatsapp, _audio(phone, f"wamid.{uuid.uuid4().hex}", media_id))
    assert [t for t in queue.enqueued if t.task == OWNER_VOICE_NOTE_TASK] == []


async def _queued_audio(
    client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp, data: bytes
) -> str:
    phone = await _linked(client, ws, fake, kinds=["approval_waiting"])
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    fake.add_media(media_id, data, "audio/ogg")
    await _post(client, fake, _audio(phone, f"wamid.{uuid.uuid4().hex}", media_id))
    return phone


def _long_ogg() -> bytes:
    # The last Ogg page says 2 hours; the file is small enough to pass the size limit.
    page = b"OggS" + b"\x00\x04" + struct.pack("<q", 48_000 * 7200) + b"\x00" * 16
    return b"OggS" + b"\x00" * 2_000_000 + page


async def test_a_two_hour_recording_is_refused_as_too_long(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    await _queued_audio(client, ws, owner_whatsapp, _long_ogg())
    voice_queue = FakeTaskQueue()
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "refused"
    assert await _notes(ws) == []
    assert voice_queue.enqueued == []


async def test_a_crash_before_anything_else_cannot_make_a_second_note(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    await _queued_audio(client, ws, owner_whatsapp, OGG)
    voice_queue = FakeTaskQueue()
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "stored"
    # The task died after the commit and is delivered again (nothing else was written): the same
    # derived id answers duplicate, and a second insert of that id cannot succeed either.
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "duplicate"
    [note] = await _notes(ws)
    [task] = [t for t in queue.enqueued if t.task == OWNER_VOICE_NOTE_TASK]
    event = InboundEvent.model_validate(task.payload["event"])
    assert note.id == voice_note_id(ws.tenant_id, event.provider_message_id)
    assert len(await _notes(ws)) == 1


@pytest.mark.parametrize("change", ["revoked", "suspended", "member_disabled", "other_workspace"])
async def test_the_task_rechecks_the_link_and_membership(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
    change: str,
) -> None:
    phone = await _queued_audio(client, ws, owner_whatsapp, OGG)
    async with system_session(ws.sessions) as s:
        if change == "member_disabled":
            await s.execute(
                text("UPDATE memberships SET status = 'disabled' WHERE user_id = :u"),
                {"u": ws.owner_id},
            )
        else:
            values: dict[str, Any] = {
                "revoked": {"revoked_at": clock.now()},
                "suspended": {"suspended_until": clock.now() + timedelta(hours=1)},
                "other_workspace": {"active_tenant_id": uuid.uuid4()},
            }[change]
            await s.execute(
                update(UserChannel).where(UserChannel.address == phone).values(**values)
            )
    voice_queue = FakeTaskQueue()
    assert await _run_task(ws, owner_whatsapp, queue, storage, voice_queue) == "dropped"
    assert await _notes(ws) == []
    assert voice_queue.enqueued == []
