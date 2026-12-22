"""Voice notes (#127, AG3.3; ADR 0210 §7, ADR 0463 "Voice notes").

A person records or uploads a note; it is stored (virus-scanned, in object storage), transcribed
through the router's transcribe mode, and the transcript is read into suggestions (task, note,
memory, reply, question) that a person accepts or rejects. Nothing is applied on its own:

- accepting a `task` creates a task, a `note` a comment on the record, a `memory` a proposed
  memory waiting in Approvals as `confirm_memory`, a `reply` a draft message waiting in Approvals
  (content `ai_text`, risk flag `voice_origin`), a `question` a Purser conversation;
- a party's note (`party_whatsapp`, untrusted) proposes nothing: its transcript goes to the inbox
  through the intake path like any inbound message, whose security screen holds a bank-detail
  change;
- AI off: upload, play and typing the transcript (the manual twin) work; no model or speech call;
- shadow: transcription and reading run and are recorded to `shadow_runs` only.

Two services:
- `VoiceNoteService`: the API's reads and writes, in the request's tenant transaction;
- `VoiceProcessor`: the transcription job (worker). It never holds a transaction across a model
  or speech call.
"""

from __future__ import annotations

import asyncio
import builtins
import re
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Final, Protocol

from pydantic import JsonValue

from app.ai.readers.base import Reader
from app.ai.readers.voice_note import MeetingNotesReader, VoiceNoteReader, voice_input
from app.ai.router.batch import AudioInput
from app.ai.router.router import ModelRouter, RunContext
from app.ai.schemas.transcript import Transcript, TranscriptSegment
from app.ai.schemas.voice_note import VoiceFact, VoiceNoteFacts
from app.clients.queue.base import TaskQueue
from app.clients.scanning.base import VirusScanner
from app.clients.storage.base import ObjectStorage
from app.core import channel_hold, clock
from app.core.ai_features import AIFeature, AIMode
from app.core.ai_usage import minutes_from_seconds
from app.core.approval_constants import ActionType, AutomationKey, RiskFlag
from app.core.constants import AuditAction, Channel, TaskQueueName
from app.core.copy.voice_notes import VOICE_NOTES as COPY
from app.core.exceptions import (
    AIFeatureDisabledError,
    BadRequestError,
    ConflictError,
    FileRejectedError,
    NotFoundError,
    PayloadTooLargeError,
    UnprocessableError,
    UnsupportedMediaTypeError,
)
from app.core.http import ensure_version
from app.core.ids import new_id
from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.core.logging import get_logger
from app.core.owner_channel_constants import (
    VoiceNoteOrigin,
    VoiceNoteStatus,
    VoiceProposalKind,
    VoiceProposalStatus,
)
from app.core.permissions import Permission
from app.core.provenance import ContentProvenance
from app.core.purser_constants import ConversationStatus, MemoryKind, MemoryScope, MemorySource
from app.core.shadow import ShadowJob, shadow_scope
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.purser import PurserConversation
from app.models.voice_note import VoiceNote, VoiceNoteProposal
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.party import PartyRepository
from app.repositories.purser import PurserConversationRepository, PurserLookupRepository
from app.repositories.records import MemberDirectory
from app.repositories.shadow import ShadowRunRepository
from app.repositories.voice_note import (
    VoiceLookupRepository,
    VoiceNoteFilters,
    VoiceNoteProposalRepository,
    VoiceNoteRepository,
)
from app.schemas.approval import ProposalCreate, Reasoning
from app.schemas.auth import CurrentUser
from app.schemas.memory import MemoryProposal, ProvenanceEntry
from app.schemas.pagination import Page
from app.schemas.records import CommentCreate, SubjectRefRead, TaskCreate
from app.schemas.shadow import ShadowRunCreate
from app.schemas.voice_note import (
    PartyRef,
    PersonRef,
    TranscriptRead,
    TranscriptSegmentRead,
    VoiceEvidenceRead,
    VoiceListQuery,
    VoiceNoteRead,
    VoiceNoteShadowOutput,
    VoiceNoteUpdate,
    VoiceNoteUpload,
    VoiceProposalAccept,
    VoiceProposalRead,
    VoiceProposalReject,
    VoiceRecordRef,
)
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_usage_emitters import voice_minutes
from app.services.ai_usage_service import UsageMeter
from app.services.approval_service import ApprovalService
from app.services.comment_service import CommentService
from app.services.intake.normalize import NormalizedMessage
from app.services.memory_service import MemoryService
from app.services.record_support import ensure_can_see_archived, subject_ref
from app.services.shadow.sink import DbShadowSink
from app.services.subject_access import Subject, SubjectAccess
from app.services.task_service import TaskService

log = get_logger("voice_notes")

SUBJECT: Final = "voice_note"
TRANSCRIBE_TASK: Final = "eximflow.voice.transcribe"
VOICE_TRANSCRIBE: Final = "voice_transcribe"
MAX_BYTES: Final = 25 * 2**20
MAX_SECONDS: Final = Decimal(20 * 60)
# Recordings this long are calls or meetings: read with `meeting_notes` (several speakers,
# agreed follow-ups) instead of `voice_note_read`.
MEETING_SECONDS: Final = Decimal(5 * 60)
# A note still `transcribing` this long after its last change has lost its worker: it may be
# transcribed again (the person's typed text is accepted at any time).
STALE_TRANSCRIBING: Final = timedelta(minutes=15)


def transcribing_is_stale(updated_at: datetime, now: datetime) -> bool:
    return now - updated_at >= STALE_TRANSCRIBING


# A quote may sit up to this far past the recorded duration (rounding of the client's measure).
END_SLACK_MS: Final = 1000
FOUR_PLACES: Final = Decimal("0.0001")
TEXT_MAX: Final = 2000

_EXTENSIONS: Final[dict[str, str]] = {
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
}


# ================================================================ pure helpers


def sniff_audio(data: bytes) -> str | None:
    """The audio type from the bytes (never from the declared type or the name): OGG (Opus),
    M4A/MP4 audio, MP3, WAV or WebM; None for anything else."""
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    return None


def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", folded).split())


def quote_in_transcript(quote: str, transcript: str) -> bool:
    """The quote is the transcript's own words (case, punctuation and spacing aside)."""
    wanted = _norm(quote)
    return bool(wanted) and wanted in _norm(transcript)


def match_assignee(name: str | None, members: Sequence[tuple[uuid.UUID, str]]) -> uuid.UUID | None:
    """The one member a spoken name means (full name, else first name); None when no member or
    more than one matches. Names never become ids any other way."""
    if not name or not _norm(name):
        return None
    spoken = _norm(name)
    full = [u for u, n in members if _norm(n) == spoken]
    if len(full) == 1:
        return full[0]
    if full:
        return None
    first = spoken.split()[0]
    by_first = [u for u, n in members if _norm(n).split()[:1] == [first]]
    return by_first[0] if len(by_first) == 1 else None


@dataclass(frozen=True)
class CheckedFact:
    fact: VoiceFact
    assignee_user_id: uuid.UUID | None
    due_at: datetime | None


def check_facts(
    facts: VoiceNoteFacts,
    transcript: str,
    *,
    duration_ms: int,
    members: Sequence[tuple[uuid.UUID, str]],
) -> list[CheckedFact]:
    """Keep only the suggestions whose evidence holds: the quote is in the transcript and its span
    lies inside the recording (hard rule 5). Text the model made up is dropped, not repaired."""
    out: list[CheckedFact] = []
    for fact in facts.proposals:
        ev = fact.evidence
        if ev.end_ms < ev.start_ms or ev.end_ms > duration_ms + END_SLACK_MS:
            continue
        if not quote_in_transcript(ev.quote, transcript):
            continue
        assignee = (
            match_assignee(fact.assignee_name, members)
            if fact.kind is VoiceProposalKind.TASK
            else None
        )
        due = datetime.combine(fact.due_on, time(12, 0), tzinfo=UTC) if fact.due_on else None
        out.append(CheckedFact(fact, assignee, due))
    return out


def transcript_json(
    transcript: Transcript, *, confidence: Decimal | None = None
) -> dict[str, JsonValue]:
    return {
        "text": transcript.text,
        "segments": [s.model_dump(mode="json") for s in transcript.segments],
        "confidence": str(confidence) if confidence is not None else None,
        "edited_by_person": False,
        "translated_text": None,
        "language": transcript.language,
        # False until the reading's suggestions are saved: a redelivered job resumes there.
        "read": False,
    }


def _transcript_read(raw: dict[str, Any] | None, edited: bool) -> TranscriptRead | None:
    if not raw:
        return None
    confidence = raw.get("confidence")
    return TranscriptRead(
        text=str(raw.get("text") or ""),
        segments=[TranscriptSegmentRead.model_validate(s) for s in raw.get("segments") or []],
        confidence=Decimal(str(confidence)) if confidence is not None else None,
        edited_by_person=edited or bool(raw.get("edited_by_person")),
        translated_text=raw.get("translated_text"),
    )


def _segments(raw: dict[str, Any] | None) -> list[TranscriptSegment]:
    return [TranscriptSegment.model_validate(s) for s in (raw or {}).get("segments") or []]


def _short(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _conflict(key: str, code: str, **fmt: str) -> ConflictError:
    return ConflictError(COPY[key].format(**fmt), details={"code": code})


# ================================================================ the API's service


@dataclass(frozen=True)
class UploadedAudio:
    filename: str | None
    content_type: str | None
    data: bytes


@dataclass(frozen=True)
class VoiceSettings:
    signed_url_ttl: timedelta
    transcription_available: bool = False


@dataclass(frozen=True)
class VoiceRepositories:
    notes: VoiceNoteRepository
    proposals: VoiceNoteProposalRepository
    lookups: VoiceLookupRepository
    parties: PartyRepository
    contacts: PurserLookupRepository
    conversations: PurserConversationRepository
    audit: AuditRepository
    events: EventRepository


class FeatureModes(Protocol):
    async def mode(self, feature: AIFeature) -> AIMode: ...


@dataclass(frozen=True)
class AcceptTargets:
    """Where accepted suggestions go; each is the service that owns that record."""

    tasks: TaskService
    comments: CommentService
    approvals: ApprovalService
    memory: MemoryService


class VoiceNoteService:
    def __init__(
        self,
        ctx: TenantContext,
        current: CurrentUser,
        repos: VoiceRepositories,
        access: SubjectAccess,
        storage: ObjectStorage,
        scanner: VirusScanner,
        queue: TaskQueue,
        features: FeatureModes,
        settings: VoiceSettings,
        targets: AcceptTargets,
    ) -> None:
        self._ctx = ctx
        self._current = current
        self._r = repos
        self._access = access
        self._storage = storage
        self._scanner = scanner
        self._queue = queue
        self._features = features
        self._settings = settings
        self._targets = targets

    # ---------------------------------------------------------------- reads

    async def list(
        self, query: VoiceListQuery, *, cursor: str | None, limit: int | None
    ) -> Page[VoiceNoteRead]:
        ensure_can_see_archived(self._access.permissions, query.include_archived)
        rows, next_cursor = await self._r.notes.search(
            VoiceNoteFilters(
                q=(query.q or "").strip() or None,
                origin=query.origin.value if query.origin else None,
                status=query.status.value if query.status else None,
                include_archived=query.include_archived,
            ),
            cursor=cursor,
            limit=limit,
        )
        return Page(items=await self._reads(rows), next_cursor=next_cursor)

    async def get(self, note_id: uuid.UUID) -> VoiceNoteRead:
        return await self._read(await self._require(note_id))

    # ---------------------------------------------------------------- upload

    async def upload(self, audio: UploadedAudio, meta: VoiceNoteUpload) -> VoiceNoteRead:
        data = audio.data
        if not data:
            raise BadRequestError(COPY["empty_file"], details={"code": "voice_note_empty"})
        if len(data) > MAX_BYTES:
            raise PayloadTooLargeError(
                COPY["too_large"].format(limit_mb=MAX_BYTES // 2**20),
                details={"code": "voice_note_too_large", "limit_bytes": MAX_BYTES},
            )
        mime = sniff_audio(data)
        if mime is None:
            raise UnsupportedMediaTypeError(
                COPY["unsupported_type"],
                details={"code": "voice_note_unsupported_type"},
                context={"declared": audio.content_type},
            )
        if meta.duration_seconds <= 0:
            raise UnprocessableError(
                COPY["duration_invalid"], details={"code": "voice_note_duration_invalid"}
            )
        if meta.duration_seconds > MAX_SECONDS:
            raise UnprocessableError(
                COPY["too_long"].format(limit_min=int(MAX_SECONDS // 60)),
                details={"code": "voice_note_too_long", "limit_seconds": int(MAX_SECONDS)},
            )
        if (meta.subject_type is None) != (meta.subject_id is None):
            raise UnprocessableError(
                COPY["subject_pair"], details={"code": "voice_note_subject_pair"}
            )
        if meta.subject_type is not None and meta.subject_id is not None:
            await self._access.require(meta.subject_type, meta.subject_id, write=True)
        scan = await self._scanner.scan(data, audio.filename or "voice-note")
        if not scan.clean:
            log.warning("voice_note_blocked_by_scan", signature=scan.signature)
            raise FileRejectedError(COPY["rejected"])
        note_id = new_id()
        key = f"voice-notes/{note_id}{_EXTENSIONS[mime]}"
        await self._storage.put(self._ctx, key, data, mime)
        note = await self._r.notes.add(
            VoiceNote(
                id=note_id,
                tenant_id=self._ctx.tenant_id,
                origin=VoiceNoteOrigin.UPLOAD.value,
                recorded_by_membership_id=self._current.membership_id,
                language=meta.language or None,
                duration_seconds=meta.duration_seconds,
                size_bytes=len(data),
                mime_type=mime,
                object_key=key,
                status=VoiceNoteStatus.STORED.value,
                subject_type=meta.subject_type.value if meta.subject_type else None,
                subject_id=meta.subject_id,
                untrusted=False,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._record(note, AuditAction.CREATE, "voice_note.uploaded", COPY["uploaded"])
        if self._settings.transcription_available and await self._features.mode(
            AIFeature.VOICE_NOTES
        ) in (AIMode.ON, AIMode.SHADOW):
            await self._enqueue(note)
        await self._r.notes.refresh(note)
        return await self._read(note)

    async def request_transcription(self, note_id: uuid.UUID) -> VoiceNoteRead:
        """Queue (again) the transcription of a stored or failed note. The route depends on
        `require_ai(VOICE_NOTES)`: with the feature off it never gets here (409)."""
        note = await self._require(note_id, lock=True)
        self._writable(note)
        if note.status == VoiceNoteStatus.TRANSCRIBING.value and not transcribing_is_stale(
            note.updated_at, clock.now()
        ):
            raise _conflict("busy", "voice_note_busy")
        if note.status == VoiceNoteStatus.TRANSCRIBED.value:
            raise _conflict("already_transcribed", "voice_note_transcribed")
        if not self._settings.transcription_available:
            raise _conflict("transcription_unavailable", "voice_transcription_unavailable")
        await self._enqueue(note)
        return await self._read(note)

    async def _enqueue(self, note: VoiceNote) -> None:
        await self._queue.enqueue(
            TRANSCRIBE_TASK,
            self._ctx,
            {"voice_note_id": str(note.id)},
            queue=TaskQueueName.AI_FAST,
        )

    # ---------------------------------------------------------------- manual twin and subject

    async def update(
        self, note_id: uuid.UUID, data: VoiceNoteUpdate, *, expected_version: int
    ) -> VoiceNoteRead:
        note = await self._require(note_id, lock=True)
        self._writable(note)
        # Allowed while `transcribing` too (manual twin): the person's text wins, and the job
        # does not overwrite a transcribed note.
        ensure_version(expected_version, note.version)
        changes: dict[str, Any] = {}
        if "transcript_text" in data.model_fields_set:
            if data.transcript_text is None:
                raise UnprocessableError(
                    COPY["transcript_empty"], details={"code": "voice_note_transcript_empty"}
                )
            before = (note.transcript or {}).get("text")
            note.transcript = {
                "text": data.transcript_text,
                # Typed words have no timings; the recording's own segments no longer match.
                "segments": [],
                "confidence": None,
                "edited_by_person": True,
                "translated_text": None,
                "language": (note.transcript or {}).get("language") or note.language,
            }
            note.transcript_edited = True
            if note.status != VoiceNoteStatus.TRANSCRIBED.value:
                changes["status"] = {"from": note.status, "to": VoiceNoteStatus.TRANSCRIBED.value}
                note.status = VoiceNoteStatus.TRANSCRIBED.value
                note.failure_reason = None
            changes["transcript"] = {
                "from_chars": len(before or ""),
                "to_chars": len(data.transcript_text),
            }
        if "subject" in data.model_fields_set:
            new_type = data.subject.type.value if data.subject else None
            new_id_ = data.subject.id if data.subject else None
            if data.subject is not None:
                await self._access.require(data.subject.type, data.subject.id, write=True)
            if (new_type, new_id_) != (note.subject_type, note.subject_id):
                changes["subject"] = {
                    "from": f"{note.subject_type}:{note.subject_id}" if note.subject_id else None,
                    "to": f"{new_type}:{new_id_}" if new_id_ else None,
                }
                note.subject_type, note.subject_id = new_type, new_id_
        if not changes:
            return await self._read(note)
        self._touch(note)
        summary = COPY["transcript_edited"] if "transcript" in changes else COPY["subject_changed"]
        await self._record(note, AuditAction.UPDATE, "voice_note.updated", summary, changes)
        return await self._read(note)

    # ---------------------------------------------------------------- archive / restore

    async def archive(self, note_id: uuid.UUID) -> VoiceNoteRead:
        note = await self._require(note_id, lock=True)
        if note.archived_at is not None:
            raise _conflict("archived", "voice_note_archived")
        note.archived_at = clock.now()
        self._touch(note)
        await self._record(
            note,
            AuditAction.ARCHIVE,
            "voice_note.archived",
            COPY["archived_line"],
            {"archived": {"from": False, "to": True}},
        )
        return await self._read(note)

    async def restore(self, note_id: uuid.UUID) -> VoiceNoteRead:
        note = await self._require(note_id, lock=True)
        if note.archived_at is None:
            raise _conflict("not_archived", "voice_note_not_archived")
        note.archived_at = None
        self._touch(note)
        await self._record(
            note,
            AuditAction.RESTORE,
            "voice_note.restored",
            COPY["restored_line"],
            {"archived": {"from": True, "to": False}},
        )
        return await self._read(note)

    # ---------------------------------------------------------------- suggestions

    async def accept(
        self, note_id: uuid.UUID, proposal_id: uuid.UUID, data: VoiceProposalAccept
    ) -> VoiceNoteRead:
        note, proposal = await self._open_proposal(note_id, proposal_id)
        kind = VoiceProposalKind(proposal.kind)
        text = data.text or proposal.text
        if data.assignee_id is not None and kind is VoiceProposalKind.TASK:
            members = await self._r.lookups.user_names([data.assignee_id])
            if data.assignee_id not in members:
                raise UnprocessableError(
                    COPY["assignee_not_member"], details={"code": "assignee_not_member"}
                )
        subject = self._subject_of(proposal, note)
        result: VoiceRecordRef
        match kind:
            case VoiceProposalKind.TASK:
                result = await self._accept_task(proposal, subject, text, data)
            case VoiceProposalKind.NOTE:
                result = await self._accept_note(subject, text)
            case VoiceProposalKind.MEMORY:
                result = await self._accept_memory(note, proposal, subject, text)
            case VoiceProposalKind.REPLY:
                result = await self._accept_reply(note, subject, text)
            case VoiceProposalKind.QUESTION:
                result = await self._accept_question(text)
        now = clock.now()
        before = proposal.text
        proposal.text = text
        if kind is VoiceProposalKind.TASK:
            if data.due_at is not None:
                proposal.due_at = data.due_at
            if data.assignee_id is not None:
                proposal.assignee_user_id = data.assignee_id
        proposal.status = VoiceProposalStatus.ACCEPTED.value
        proposal.result_type, proposal.result_id = result.type, result.id
        proposal.decided_at, proposal.decided_by = now, self._ctx.actor_id
        self._touch(note)
        await self._record(
            note,
            AuditAction.APPROVE,
            "voice_note.proposal_accepted",
            COPY["accepted_line"].format(kind=kind.value),
            {
                "proposal": str(proposal.id),
                "kind": kind.value,
                "result": f"{result.type}:{result.id}",
                "edited": text != before,
            },
        )
        return await self._read(note)

    async def reject(
        self, note_id: uuid.UUID, proposal_id: uuid.UUID, data: VoiceProposalReject
    ) -> VoiceNoteRead:
        note, proposal = await self._open_proposal(note_id, proposal_id)
        proposal.status = VoiceProposalStatus.REJECTED.value
        proposal.reject_reason = data.reason
        proposal.decided_at, proposal.decided_by = clock.now(), self._ctx.actor_id
        self._touch(note)
        await self._record(
            note,
            AuditAction.REJECT,
            "voice_note.proposal_rejected",
            COPY["rejected_line"].format(kind=proposal.kind),
            {"proposal": str(proposal.id), "kind": proposal.kind, "reason": data.reason},
        )
        return await self._read(note)

    async def _open_proposal(
        self, note_id: uuid.UUID, proposal_id: uuid.UUID
    ) -> tuple[VoiceNote, VoiceNoteProposal]:
        note = await self._require(note_id, lock=True)
        self._writable(note)
        proposal = await self._r.proposals.get_on_note(note.id, proposal_id, lock=True)
        if proposal is None:
            raise NotFoundError(COPY["proposal_not_found"])
        if proposal.status != VoiceProposalStatus.PROPOSED.value:
            raise _conflict("proposal_decided", "voice_proposal_decided", status=proposal.status)
        return note, proposal

    @staticmethod
    def _subject_of(
        proposal: VoiceNoteProposal, note: VoiceNote
    ) -> tuple[SubjectType, uuid.UUID] | None:
        if proposal.subject_type and proposal.subject_id:
            return SubjectType(proposal.subject_type), proposal.subject_id
        if note.subject_type and note.subject_id:
            return SubjectType(note.subject_type), note.subject_id
        return None

    def _needs_record(
        self, subject: tuple[SubjectType, uuid.UUID] | None, kind: VoiceProposalKind
    ) -> tuple[SubjectType, uuid.UUID]:
        if subject is None:
            raise UnprocessableError(
                COPY["needs_record"].format(kind=kind.value),
                details={"code": "voice_proposal_needs_record"},
            )
        return subject

    async def _accept_task(
        self,
        proposal: VoiceNoteProposal,
        subject: tuple[SubjectType, uuid.UUID] | None,
        text: str,
        data: VoiceProposalAccept,
    ) -> VoiceRecordRef:
        kind, record_id = self._needs_record(subject, VoiceProposalKind.TASK)
        evidence = proposal.evidence or {}
        task = await self._targets.tasks.create(
            TaskCreate(
                subject_type=kind,
                subject_id=record_id,
                title=_short(text, 300),
                detail=_short(str(evidence.get("quote") or ""), 5000) or None,
                assignee_user_id=data.assignee_id or proposal.assignee_user_id,
                due_at=data.due_at or proposal.due_at,
            )
        )
        return VoiceRecordRef(type="task", id=task.id, label=task.title)

    async def _accept_note(
        self, subject: tuple[SubjectType, uuid.UUID] | None, text: str
    ) -> VoiceRecordRef:
        kind, record_id = self._needs_record(subject, VoiceProposalKind.NOTE)
        comment = await self._targets.comments.create(
            CommentCreate(subject_type=kind, subject_id=record_id, body=text)
        )
        return VoiceRecordRef(type="comment", id=comment.id, label=_short(text, 120))

    def _reasoning(self, note: VoiceNote, if_approved: str) -> Reasoning:
        return Reasoning(
            trigger=COPY["trigger"].format(date=note.created_at.date().isoformat()),
            reasoning=COPY["reasoning"],
            if_approved=if_approved,
        )

    async def _accept_memory(
        self,
        note: VoiceNote,
        proposal: VoiceNoteProposal,
        subject: tuple[SubjectType, uuid.UUID] | None,
        text: str,
    ) -> VoiceRecordRef:
        scope, scope_id = MemoryScope.TENANT, None
        if subject is not None and subject[0] is SubjectType.PARTY:
            scope, scope_id = MemoryScope.PARTY, subject[1]
        elif subject is not None and subject[0] is SubjectType.PRODUCT:
            scope, scope_id = MemoryScope.PRODUCT, subject[1]
        quote = str((proposal.evidence or {}).get("quote") or text)
        memory_text = _short(text, 1000)
        item = await self._targets.memory.propose(
            MemoryProposal(
                scope=scope,
                scope_id=scope_id,
                kind=MemoryKind.FACT,
                text=memory_text,
                source=MemorySource.PURSER,
                provenance=[
                    ProvenanceEntry(
                        kind="voice_note",
                        ref=str(note.id),
                        summary=_short(quote, 500),
                        at=clock.now(),
                    )
                ],
                confidence=proposal.confidence or Decimal("0.5"),
                dedupe_key=f"voice_note:{proposal.id}",
            )
        )
        outcome = await self._targets.approvals.propose(
            ProposalCreate(
                automation=AutomationKey.PURSER,
                action_type=ActionType.CONFIRM_MEMORY,
                summary=_short(COPY["memory_summary"].format(text=memory_text), 300),
                subject_type="memory_item",
                subject_id=item.id,
                recipient_party_id=scope_id if scope is MemoryScope.PARTY else None,
                payload={"memory_id": str(item.id), "text": memory_text, "scope": scope.value},
                reasoning=self._reasoning(note, COPY["if_approved_memory"]),
                risk_flags=[RiskFlag.VOICE_ORIGIN],
                content_provenance=ContentProvenance.AI_TEXT,
                dedupe_key=f"voice_note_memory:{proposal.id}",
            )
        )
        await self._targets.memory.link_approval(item.id, outcome.approval.id)
        return VoiceRecordRef(
            type="approval", id=outcome.approval.id, label=outcome.approval.summary
        )

    async def _accept_reply(
        self, note: VoiceNote, subject: tuple[SubjectType, uuid.UUID] | None, text: str
    ) -> VoiceRecordRef:
        if subject is None or subject[0] is not SubjectType.PARTY:
            raise UnprocessableError(
                COPY["reply_needs_party"], details={"code": "voice_reply_needs_party"}
            )
        await self._access.require(SubjectType.PARTY, subject[1])
        party = await self._r.parties.get_live(subject[1])
        if party is None:
            raise NotFoundError(COPY["not_found"])
        name = party.display_name or party.legal_name
        channel = Channel(party.preferred_channel or Channel.EMAIL.value)
        if channel_hold.blocked(channel) or channel not in (Channel.EMAIL, Channel.WHATSAPP):
            channel = Channel.EMAIL
        contacts = await self._r.contacts.contacts(party.id)
        contact = next(
            (c for c in contacts if (c.email if channel is Channel.EMAIL else c.whatsapp)), None
        )
        if contact is None and channel is Channel.EMAIL and not channel_hold.blocked("whatsapp"):
            contact = next((c for c in contacts if c.whatsapp), None)
            channel = Channel.WHATSAPP if contact is not None else channel
        if contact is None:
            raise UnprocessableError(
                COPY["reply_no_contact"].format(name=name),
                details={"code": "voice_reply_no_contact"},
            )
        outcome = await self._targets.approvals.propose(
            ProposalCreate(
                automation=AutomationKey.PURSER,
                action_type=ActionType.SEND_MESSAGE,
                summary=_short(COPY["reply_summary"].format(name=name, text=text), 300),
                channel=channel,
                recipient_party_id=party.id,
                recipient_contact_ids=[contact.id],
                payload={"body": text},
                reasoning=self._reasoning(note, COPY["if_approved_reply"].format(name=name)),
                risk_flags=[RiskFlag.VOICE_ORIGIN],
                content_provenance=ContentProvenance.AI_TEXT,
            )
        )
        return VoiceRecordRef(
            type="approval", id=outcome.approval.id, label=outcome.approval.summary
        )

    async def _accept_question(self, text: str) -> VoiceRecordRef:
        title = _short(COPY["question_title"].format(text=text), 200)
        conversation = await self._r.conversations.add(
            PurserConversation(
                tenant_id=self._ctx.tenant_id,
                user_id=self._current.user_id,
                entity_access=sorted(self._current.entity_ids)
                if self._current.entity_ids is not None
                else None,
                access_key=self._current.purser_access_key,
                title=title,
                status=ConversationStatus.ACTIVE.value,
                message_count=0,
            )
        )
        return VoiceRecordRef(type="purser_conversation", id=conversation.id, label=title)

    # ---------------------------------------------------------------- internals

    async def _require(self, note_id: uuid.UUID, *, lock: bool = False) -> VoiceNote:
        note = await self._r.notes.get_note(note_id, lock=lock)
        if note is None:
            raise NotFoundError(COPY["not_found"])
        return note

    @staticmethod
    def _writable(note: VoiceNote) -> None:
        if note.archived_at is not None:
            raise _conflict("archived", "voice_note_archived")

    def _touch(self, note: VoiceNote) -> None:
        note.version += 1
        note.updated_by = self._ctx.actor_id
        note.updated_at = clock.now()

    async def _record(
        self,
        note: VoiceNote,
        action: AuditAction,
        event: str,
        summary: str,
        changes: dict[str, Any] | None = None,
    ) -> None:
        await self._r.notes.flush()
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=note.id,
            summary=summary,
            changes=changes or {},
        )
        await self._r.events.append(
            self._ctx,
            type=event,
            subject_type=SUBJECT,
            subject_id=note.id,
            payload={"voice_note_id": str(note.id), "version": note.version},
        )

    async def _read(self, note: VoiceNote) -> VoiceNoteRead:
        return (await self._reads([note]))[0]

    async def _reads(self, notes: Sequence[VoiceNote]) -> builtins.list[VoiceNoteRead]:
        if not notes:
            return []
        proposals = await self._r.proposals.for_notes([n.id for n in notes])
        by_note: dict[uuid.UUID, list[VoiceNoteProposal]] = {}
        for p in proposals:
            by_note.setdefault(p.voice_note_id, []).append(p)
        members = await self._r.lookups.membership_names(
            [n.recorded_by_membership_id for n in notes if n.recorded_by_membership_id]
        )
        parties = await self._r.lookups.parties([n.party_id for n in notes if n.party_id])
        assignees = await self._r.lookups.user_names(
            [p.assignee_user_id for p in proposals if p.assignee_user_id]
        )
        pairs: set[tuple[SubjectType, uuid.UUID]] = set()
        for kind, ref in [
            *((n.subject_type, n.subject_id) for n in notes),
            *((p.subject_type, p.subject_id) for p in proposals),
        ]:
            if kind and ref:
                pairs.add((SubjectType(kind), ref))
        subjects = await self._access.visible(pairs) if pairs else {}
        ttl = self._settings.signed_url_ttl
        out: list[VoiceNoteRead] = []
        for note in notes:
            recorder = members.get(note.recorded_by_membership_id or uuid.UUID(int=0))
            party = parties.get(note.party_id) if note.party_id else None
            out.append(
                VoiceNoteRead(
                    id=note.id,
                    version=note.version,
                    created_at=note.created_at,
                    updated_at=note.updated_at,
                    archived_at=note.archived_at,
                    origin=VoiceNoteOrigin(note.origin),
                    recorded_by=PersonRef(id=recorder[0], name=recorder[1]) if recorder else None,
                    party=PartyRef(id=party.id, name=party.name, country=party.country)
                    if party
                    else None,
                    language=note.language,
                    duration_seconds=note.duration_seconds,
                    size_bytes=note.size_bytes,
                    mime_type=note.mime_type,
                    audio_url=await self._storage.signed_url(self._ctx, note.object_key, ttl),
                    status=VoiceNoteStatus(note.status),
                    failure_reason=note.failure_reason,
                    transcript=_transcript_read(note.transcript, note.transcript_edited),
                    subject=self._subject_read(subjects, note.subject_type, note.subject_id),
                    proposals=[
                        self._proposal_read(p, subjects, assignees)
                        for p in by_note.get(note.id, [])
                    ],
                    untrusted=note.untrusted,
                    billed_minutes=note.billed_minutes,
                )
            )
        return out

    @staticmethod
    def _subject_read(
        subjects: dict[tuple[SubjectType, uuid.UUID], Subject],
        subject_type: str | None,
        subject_id: uuid.UUID | None,
    ) -> SubjectRefRead | None:
        if not subject_type or not subject_id:
            return None
        return subject_ref(subjects.get((SubjectType(subject_type), subject_id)))

    def _proposal_read(
        self,
        p: VoiceNoteProposal,
        subjects: dict[tuple[SubjectType, uuid.UUID], Subject],
        assignees: dict[uuid.UUID, str],
    ) -> VoiceProposalRead:
        evidence = p.evidence or {}
        assignee = (
            PersonRef(id=p.assignee_user_id, name=assignees[p.assignee_user_id])
            if p.assignee_user_id and p.assignee_user_id in assignees
            else None
        )
        return VoiceProposalRead(
            id=p.id,
            kind=VoiceProposalKind(p.kind),
            text=p.text,
            due_at=p.due_at,
            subject=self._subject_read(subjects, p.subject_type, p.subject_id),
            assignee=assignee,
            confidence=p.confidence,
            evidence=VoiceEvidenceRead(
                start_ms=int(evidence.get("start_ms") or 0),
                end_ms=int(evidence.get("end_ms") or 0),
                quote=str(evidence.get("quote") or ""),
            ),
            status=VoiceProposalStatus(p.status),
            result=VoiceRecordRef(type=p.result_type, id=p.result_id, label=_short(p.text, 120))
            if p.result_type and p.result_id
            else None,
            decided_at=p.decided_at,
            reject_reason=p.reject_reason,
        )


# ================================================================ the transcription job


class ProcessOutcome(StrEnum):
    NOT_FOUND = "not_found"
    SKIPPED = "skipped"
    OFF = "off"
    NOT_CONFIGURED = "not_configured"
    FAILED = "failed"
    TRANSCRIBED = "transcribed"
    SHADOW = "shadow"


class PartyNoteIntake(Protocol):
    """The inbox's intake path (`IntakeService.ingest`): a party's transcript enters it as an
    untrusted inbound message and meets the same security screen."""

    async def ingest(
        self,
        ctx: TenantContext,
        msg: NormalizedMessage,
        *,
        connection_id: uuid.UUID | None,
        account_id: str | None,
    ) -> object: ...


@dataclass(frozen=True)
class _Snapshot:
    id: uuid.UUID
    origin: str
    status: str
    archived: bool
    object_key: str
    mime_type: str
    duration_seconds: Decimal
    language: str | None
    subject_type: str | None
    subject_id: uuid.UUID | None
    party_id: uuid.UUID | None
    untrusted: bool


def _snapshot(note: VoiceNote) -> _Snapshot:
    return _Snapshot(
        id=note.id,
        origin=note.origin,
        status=note.status,
        archived=note.archived_at is not None,
        object_key=note.object_key,
        mime_type=note.mime_type,
        duration_seconds=note.duration_seconds,
        language=note.language,
        subject_type=note.subject_type,
        subject_id=note.subject_id,
        party_id=note.party_id,
        untrusted=note.untrusted,
    )


def party_note_message(
    note_id: uuid.UUID, text: str, *, sender: str | None, party_id: uuid.UUID | None
) -> NormalizedMessage:
    """A party's transcribed voice note as an inbound WhatsApp message (untrusted text)."""
    return NormalizedMessage(
        provider=IntegrationProvider.WHATSAPP,
        channel=ThreadChannel.WHATSAPP,
        provider_message_id=f"voice-note:{note_id}",
        external_thread_id=sender or f"voice-party:{party_id}",
        subject=None,
        from_address=sender,
        from_name=None,
        to=(),
        cc=(),
        sent_at=None,
        text=text,
        html=None,
    )


class VoiceProcessor:
    """Transcribe a note and read it into suggestions (`eximflow.voice.transcribe`). Idempotent:
    a redelivered task finds the note transcribed and does nothing; the `voice_minutes` meter is
    keyed by the note (its transcript id) so it counts once."""

    def __init__(
        self,
        sessions: SessionMaker,
        router: ModelRouter,
        storage: ObjectStorage,
        features: AIFeatureGate,
        *,
        intake: PartyNoteIntake | None = None,
        wait_s: float = 10.0,
        poll_s: float = 0.5,
    ) -> None:
        self._sessions = sessions
        self._router = router
        self._storage = storage
        self._features = features
        self._intake = intake
        self._wait_s = wait_s
        self._poll_s = poll_s

    async def _load(self, ctx: TenantContext, note_id: uuid.UUID) -> _Snapshot | None:
        """The note, waiting briefly for the upload's transaction to become visible."""
        deadline = asyncio.get_running_loop().time() + self._wait_s
        while True:
            async with tenant_session(ctx, self._sessions) as s:
                note = await VoiceNoteRepository(s).get_note(note_id)
                if note is not None:
                    return _snapshot(note)
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(self._poll_s)

    async def process(self, ctx: TenantContext, note_id: uuid.UUID) -> ProcessOutcome:
        note = await self._load(ctx, note_id)
        if note is None:
            return ProcessOutcome.NOT_FOUND
        mode = await self._features.mode(ctx, AIFeature.VOICE_NOTES)
        if mode is AIMode.OFF:
            return ProcessOutcome.OFF
        if note.archived:
            return ProcessOutcome.SKIPPED
        if note.status == VoiceNoteStatus.TRANSCRIBED.value:
            return await self._resume(ctx, note, mode)
        if VOICE_TRANSCRIBE not in self._router.config.tasks:
            # No speech vendor yet (owner decision 3): the note stays stored, a person types it.
            log.info("voice_transcribe_not_configured")
            return ProcessOutcome.NOT_CONFIGURED
        shadow = mode is AIMode.SHADOW
        if shadow:
            return await self._shadow(ctx, note)
        if not await self._mark(ctx, note.id, VoiceNoteStatus.TRANSCRIBING, None):
            return ProcessOutcome.SKIPPED
        try:
            transcript, run_id = await self._transcribe(ctx, note)
        except AIFeatureDisabledError:
            await self._mark(ctx, note.id, VoiceNoteStatus.STORED, None)
            return ProcessOutcome.OFF
        except Exception:
            await self._mark(ctx, note.id, VoiceNoteStatus.FAILED, COPY["failed_unavailable"])
            raise
        if transcript is None:
            await self._mark(ctx, note.id, VoiceNoteStatus.FAILED, COPY["failed_unavailable"])
            return ProcessOutcome.FAILED
        assert run_id is not None
        if not await self._save_transcript(ctx, note, transcript, run_id):
            return ProcessOutcome.SKIPPED
        if note.untrusted or note.origin == VoiceNoteOrigin.PARTY_WHATSAPP.value:
            await self._to_inbox(ctx, note, transcript.text)
            return ProcessOutcome.TRANSCRIBED
        await self._read_and_save(ctx, note, transcript)
        return ProcessOutcome.TRANSCRIBED

    async def _read_and_save(
        self, ctx: TenantContext, note: _Snapshot, transcript: Transcript
    ) -> bool:
        read = await self._read_facts(ctx, note, transcript)
        if read is None:
            return False
        facts, run_id, model, prompt_version = read
        return await self._save_proposals(ctx, note, facts, run_id, model, prompt_version)

    async def _resume(self, ctx: TenantContext, snap: _Snapshot, mode: AIMode) -> ProcessOutcome:
        """A redelivered job on a transcribed note: if the transcript was saved by the job but its
        suggestions were never written (the worker died in between), read it now; else nothing."""
        if mode is not AIMode.ON or snap.untrusted:
            return ProcessOutcome.SKIPPED
        if snap.origin == VoiceNoteOrigin.PARTY_WHATSAPP.value:
            return ProcessOutcome.SKIPPED
        async with tenant_session(ctx, self._sessions) as s:
            note = await VoiceNoteRepository(s).get_note(snap.id)
            raw = (note.transcript or {}) if note is not None else {}
            if note is None or note.transcript_edited or raw.get("read") is not False:
                return ProcessOutcome.SKIPPED
            if await VoiceNoteProposalRepository(s).for_notes([snap.id]):
                return ProcessOutcome.SKIPPED
        transcript = Transcript(
            text=str(raw.get("text") or ""),
            language=raw.get("language"),
            duration_s=snap.duration_seconds,
            segments=[TranscriptSegment.model_validate(x) for x in raw.get("segments") or []],
        )
        await self._read_and_save(ctx, snap, transcript)
        return ProcessOutcome.TRANSCRIBED

    # ---------------------------------------------------------------- steps

    async def _mark(
        self,
        ctx: TenantContext,
        note_id: uuid.UUID,
        status: VoiceNoteStatus,
        failure: str | None,
    ) -> bool:
        async with tenant_session(ctx, self._sessions) as s:
            note = await VoiceNoteRepository(s).get_note(note_id, lock=True)
            if note is None or note.status == VoiceNoteStatus.TRANSCRIBED.value:
                return False
            if (
                status is VoiceNoteStatus.TRANSCRIBING
                and note.status == VoiceNoteStatus.TRANSCRIBING.value
                and not transcribing_is_stale(note.updated_at, clock.now())
            ):
                return False  # another worker holds it
            note.status = status.value
            note.failure_reason = failure
            note.version += 1
            note.updated_at = clock.now()
            if status is VoiceNoteStatus.FAILED:
                await EventRepository(s).append(
                    ctx,
                    type="voice_note.failed",
                    subject_type=SUBJECT,
                    subject_id=note.id,
                    payload={"voice_note_id": str(note.id)},
                )
            return True

    async def _transcribe(
        self, ctx: TenantContext, note: _Snapshot
    ) -> tuple[Transcript | None, uuid.UUID | None]:
        audio = await self._storage.get(ctx, note.object_key)
        result = await self._router.transcribe(
            ctx,
            VOICE_TRANSCRIBE,
            audio=AudioInput(
                data=audio,
                media_type=note.mime_type,
                duration_s=note.duration_seconds,
                language_hints=(note.language,) if note.language else (),
            ),
            meta=RunContext(
                workflow="voice_note", node="transcribe", input_refs={"voice_note": str(note.id)}
            ),
            feature=AIFeature.VOICE_NOTES,
        )
        if not result.ok or result.output is None:
            log.info(
                "voice_transcribe_unfinished", status=result.status.value, reason=result.reason
            )
            return None, None
        return result.output, result.run.id

    async def _save_transcript(
        self, ctx: TenantContext, snap: _Snapshot, transcript: Transcript, run_id: uuid.UUID
    ) -> bool:
        async with tenant_session(ctx, self._sessions) as s:
            note = await VoiceNoteRepository(s).get_note(snap.id, lock=True)
            if note is None or note.status == VoiceNoteStatus.TRANSCRIBED.value:
                return False
            seconds = transcript.duration_s if transcript.duration_s > 0 else note.duration_seconds
            note.transcript = transcript_json(transcript)
            note.transcript_edited = False
            note.language = transcript.language or note.language
            note.status = VoiceNoteStatus.TRANSCRIBED.value
            note.failure_reason = None
            note.billed_minutes = minutes_from_seconds(seconds)
            note.version += 1
            note.updated_at = clock.now()
            await voice_minutes(
                UsageMeter.on(ctx, s),
                transcript_id=note.id,
                seconds=seconds,
                subject_type=SUBJECT,
                subject_id=note.id,
                ai_run_ids=[run_id],
            )
            await AuditRepository(s).record(
                ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=note.id,
                summary=COPY["transcribed"],
                changes={"status": {"from": snap.status, "to": note.status}},
                ai_run_id=run_id,
            )
            await EventRepository(s).append(
                ctx,
                type="voice_note.transcribed",
                subject_type=SUBJECT,
                subject_id=note.id,
                payload={"voice_note_id": str(note.id), "version": note.version},
            )
            return True

    async def _to_inbox(self, ctx: TenantContext, note: _Snapshot, text: str) -> None:
        if self._intake is None or not text.strip():
            return
        sender: str | None = None
        if note.party_id is not None:
            async with tenant_session(ctx, self._sessions) as s:
                sender = await VoiceLookupRepository(s).party_whatsapp(note.party_id)
        await self._intake.ingest(
            ctx,
            party_note_message(note.id, text, sender=sender, party_id=note.party_id),
            connection_id=None,
            account_id=None,
        )

    async def _members(self, ctx: TenantContext) -> list[tuple[uuid.UUID, str]]:
        async with tenant_session(ctx, self._sessions) as s:
            members = await MemberDirectory(s).with_permission(Permission.TRADE_WRITE)
        return [(m.user_id, m.full_name) for m in members]

    async def _read_facts(
        self, ctx: TenantContext, note: _Snapshot, transcript: Transcript
    ) -> tuple[list[CheckedFact], uuid.UUID, str | None, str] | None:
        reader: Reader[VoiceNoteFacts] = (
            MeetingNotesReader(self._router)
            if note.duration_seconds >= MEETING_SECONDS
            else VoiceNoteReader(self._router)
        )
        result = await reader.read(
            ctx,
            voice_input(
                transcript.text,
                transcript.segments,
                note_ref=f"voice_note:{note.id}",
                context={
                    "today": clock.now().date().isoformat(),
                    "about_record": note.subject_type or "none",
                },
            ),
            workflow="voice_note",
            node="read",
        )
        if not result.ok or result.output is None:
            log.info("voice_read_unfinished", status=result.status.value, reason=result.reason)
            return None
        duration_ms = int(max(transcript.duration_s, note.duration_seconds) * 1000)
        checked = check_facts(
            result.output,
            transcript.text,
            duration_ms=duration_ms,
            members=await self._members(ctx),
        )
        dropped = len(result.output.proposals) - len(checked)
        if dropped:
            log.info("voice_read_dropped_unevidenced", dropped=dropped)
        return checked, result.run.id, result.model, result.prompt_version

    async def _save_proposals(
        self,
        ctx: TenantContext,
        note: _Snapshot,
        facts: Sequence[CheckedFact],
        run_id: uuid.UUID,
        model: str | None,
        prompt_version: str,
    ) -> bool:
        """Each suggestion keeps its evidence and the run, model and prompt version that produced
        it (hard rule 5), in its `evidence` document."""
        async with tenant_session(ctx, self._sessions) as s:
            row = await VoiceNoteRepository(s).get_note(note.id, lock=True)
            if row is None or row.transcript_edited:
                return False  # a person typed the transcript meanwhile: theirs stands
            proposals = VoiceNoteProposalRepository(s)
            if await proposals.for_notes([note.id]):
                return False  # a redelivered task: the suggestions are already there
            provenance: dict[str, JsonValue] = {
                "ai_run_id": str(run_id),
                "model": model,
                "prompt_version": prompt_version,
            }
            for c in facts:
                await proposals.add(
                    VoiceNoteProposal(
                        tenant_id=ctx.tenant_id,
                        voice_note_id=note.id,
                        kind=c.fact.kind.value,
                        text=_short(c.fact.text, TEXT_MAX),
                        due_at=c.due_at if c.fact.kind is VoiceProposalKind.TASK else None,
                        subject_type=note.subject_type,
                        subject_id=note.subject_id,
                        assignee_user_id=c.assignee_user_id,
                        confidence=_confidence(c.fact.confidence),
                        evidence={**c.fact.evidence.model_dump(mode="json"), **provenance},
                        status=VoiceProposalStatus.PROPOSED.value,
                    )
                )
            if row.transcript is not None:
                row.transcript = {**row.transcript, "read": True}
            await AuditRepository(s).record(
                ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=note.id,
                summary=COPY["proposals_ready"],
                changes={"proposals": {"from": 0, "to": len(facts)}},
                ai_run_id=run_id,
            )
            await EventRepository(s).append(
                ctx,
                type="voice_note.proposals_ready",
                subject_type=SUBJECT,
                subject_id=note.id,
                payload={
                    "voice_note_id": str(note.id),
                    "count": len(facts),
                    "ai_run_id": str(run_id),
                },
            )
            return True

    # ---------------------------------------------------------------- shadow (ADR 0212)

    async def _shadow(self, ctx: TenantContext, note: _Snapshot) -> ProcessOutcome:
        """Shadow mode: transcription and reading run inside the job's shadow scope and are
        recorded to `shadow_runs` only; the note keeps its status and shows nothing new. The meter
        counts nothing in a shadow scope (ADR 0210 §9)."""
        key = f"{ShadowJob.VOICE_NOTE_READING.value}:{note.id}"
        async with tenant_session(ctx, self._sessions) as s:
            if await ShadowRunRepository(s).by_dedupe_key(key) is not None:
                return ProcessOutcome.SKIPPED
        if note.untrusted or note.origin == VoiceNoteOrigin.PARTY_WHATSAPP.value:
            return ProcessOutcome.SHADOW  # a party's note proposes nothing, in any mode
        with shadow_scope(ShadowJob.VOICE_NOTE_READING):
            transcript, run_id = await self._transcribe(ctx, note)
            if transcript is None or run_id is None:
                return ProcessOutcome.FAILED
            read = await self._read_facts(ctx, note, transcript)
        checked, read_run, model, prompt_version = read or ([], None, None, "")
        output = VoiceNoteShadowOutput(
            language=transcript.language,
            transcript_chars=len(transcript.text),
            proposals=[
                {
                    "kind": c.fact.kind.value,
                    "text": _short(c.fact.text, TEXT_MAX),
                    "due_at": c.due_at.isoformat() if c.due_at else None,
                    "assignee_user_id": str(c.assignee_user_id) if c.assignee_user_id else None,
                    "confidence": c.fact.confidence,
                    "start_ms": c.fact.evidence.start_ms,
                    "end_ms": c.fact.evidence.end_ms,
                }
                for c in checked
            ],
        )
        async with tenant_session(ctx, self._sessions) as s:
            await DbShadowSink(ctx, ShadowRunRepository(s)).record(
                ShadowRunCreate(
                    job=ShadowJob.VOICE_NOTE_READING,
                    subject_type=SUBJECT,
                    subject_id=note.id,
                    output=output.model_dump(mode="json"),
                    context={
                        "voice_note_id": str(note.id),
                        "subject_type": note.subject_type,
                        "subject_id": str(note.subject_id) if note.subject_id else None,
                    },
                    ai_run_ids=[r for r in (run_id, read_run) if r is not None],
                    model=model,
                    prompt_version=prompt_version or None,
                    dedupe_key=key,
                )
            )
        return ProcessOutcome.SHADOW


def _confidence(value: float) -> Decimal:
    return Decimal(str(value)).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


# ================================================================ notes from WhatsApp (#124)


@dataclass(frozen=True)
class IncomingVoiceNote:
    """A voice note that arrived on WhatsApp: the owner's own (#124's owner channel) or a party's
    (an inbound message's audio). Validated like an upload."""

    data: bytes
    duration_seconds: Decimal
    origin: VoiceNoteOrigin
    recorded_by_membership_id: uuid.UUID | None = None
    party_id: uuid.UUID | None = None
    message_id: uuid.UUID | None = None
    language: str | None = None


async def store_incoming_note(
    ctx: TenantContext,
    sessions: SessionMaker,
    storage: ObjectStorage,
    scanner: VirusScanner,
    queue: TaskQueue,
    features: AIFeatureGate,
    note: IncomingVoiceNote,
) -> uuid.UUID:
    """Store a WhatsApp voice note and queue its transcription when `voice_notes` is on (or in
    shadow). A party's note is untrusted and proposes nothing. The owner-WhatsApp webhook (#124)
    calls this; it is the only entry point besides the upload API."""
    channel_hold.require_available("whatsapp")
    if note.origin not in (VoiceNoteOrigin.OWNER_WHATSAPP, VoiceNoteOrigin.PARTY_WHATSAPP):
        raise ValueError("only WhatsApp voice notes come in this way")
    party = note.origin is VoiceNoteOrigin.PARTY_WHATSAPP
    if party and note.party_id is None:
        raise ValueError("a party's voice note names its party")
    if not note.data or len(note.data) > MAX_BYTES:
        raise PayloadTooLargeError(COPY["too_large"].format(limit_mb=MAX_BYTES // 2**20))
    mime = sniff_audio(note.data)
    if mime is None:
        raise UnsupportedMediaTypeError(COPY["unsupported_type"])
    if not Decimal(0) < note.duration_seconds <= MAX_SECONDS:
        raise UnprocessableError(COPY["too_long"].format(limit_min=int(MAX_SECONDS // 60)))
    scan = await scanner.scan(note.data, "voice-note")
    if not scan.clean:
        raise FileRejectedError(COPY["rejected"])
    note_id = new_id()
    key = f"voice-notes/{note_id}{_EXTENSIONS[mime]}"
    await storage.put(ctx, key, note.data, mime)
    async with tenant_session(ctx, sessions) as s:
        await VoiceNoteRepository(s).add(
            VoiceNote(
                id=note_id,
                tenant_id=ctx.tenant_id,
                origin=note.origin.value,
                recorded_by_membership_id=note.recorded_by_membership_id,
                party_id=note.party_id,
                message_id=note.message_id,
                language=note.language,
                duration_seconds=note.duration_seconds,
                size_bytes=len(note.data),
                mime_type=mime,
                object_key=key,
                status=VoiceNoteStatus.STORED.value,
                untrusted=party,
                created_by=ctx.actor_id,
                updated_by=ctx.actor_id,
            )
        )
        await EventRepository(s).append(
            ctx,
            type="voice_note.uploaded",
            subject_type=SUBJECT,
            subject_id=note_id,
            payload={"voice_note_id": str(note_id), "origin": note.origin.value},
        )
    if await features.mode(ctx, AIFeature.VOICE_NOTES) in (AIMode.ON, AIMode.SHADOW):
        await queue.enqueue(
            TRANSCRIBE_TASK, ctx, {"voice_note_id": str(note_id)}, queue=TaskQueueName.AI_FAST
        )
    return note_id


__all__ = [
    "MAX_BYTES",
    "MAX_SECONDS",
    "TRANSCRIBE_TASK",
    "AcceptTargets",
    "IncomingVoiceNote",
    "ProcessOutcome",
    "UploadedAudio",
    "VoiceNoteService",
    "VoiceProcessor",
    "VoiceRepositories",
    "VoiceSettings",
    "check_facts",
    "match_assignee",
    "quote_in_transcript",
    "sniff_audio",
    "store_incoming_note",
]
