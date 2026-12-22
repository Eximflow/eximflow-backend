"""#127 voice notes API (AG3.3, ADR 0463 "Voice notes"): errors, audit lines and the shadow job."""

from __future__ import annotations

from typing import Final

from app.core.copy.ai_runs_api import AI_RUN_TASK_SUMMARIES
from app.core.copy.base import SHADOW_JOB_DESCRIPTIONS, SHADOW_JOB_NAMES

VOICE_NOTES: Final[dict[str, str]] = {
    "not_found": "We couldn't find that voice note.",
    "proposal_not_found": "We couldn't find that suggestion on this voice note.",
    "empty_file": "The recording is empty.",
    "too_large": "Voice notes can be up to {limit_mb} MB.",
    "too_long": "Voice notes can be up to {limit_min} minutes long.",
    "duration_invalid": "The recording's length must be more than 0 seconds.",
    "unsupported_type": "Upload the recording as OGG/Opus, M4A, MP3, WAV or WebM audio.",
    "rejected": "The recording was rejected by the virus scan.",
    "subject_pair": "Give both the record type and the record, or neither.",
    "archived": "This voice note is archived: restore it first.",
    "not_archived": "This voice note isn't archived.",
    "transcription_unavailable": "Automatic transcription is unavailable. Your recording is saved. Type the transcript instead.",
    "busy": "This voice note is being transcribed. Try again in a minute.",
    "already_transcribed": "This voice note already has a transcript: edit it instead.",
    "party_note_read_only": (
        "This voice note came from a party: its words are handled in the inbox like any message."
    ),
    "proposal_decided": "This suggestion was already {status}.",
    "needs_record": "Pick the record this {kind} belongs to first.",
    "reply_needs_party": "Pick the party this reply is for first: the note isn't about a party.",
    "reply_no_contact": "{name} has no email or WhatsApp contact to reply to.",
    "assignee_not_member": "That person isn't an active member of this workspace.",
    "transcript_empty": "The transcript can't be empty.",
    "failed_unavailable": "Transcription didn't finish. Try again, or type the note yourself.",
    "failed_unreadable": "We couldn't make out the recording. Type the note yourself.",
    "uploaded": "Voice note uploaded",
    "transcribed": "Voice note transcribed",
    "proposals_ready": "AI suggestions read from the voice note",
    "transcript_edited": "Voice note transcript edited",
    "subject_changed": "Voice note linked to a record",
    "archived_line": "Voice note archived",
    "restored_line": "Voice note restored",
    "accepted_line": "Voice note suggestion accepted ({kind})",
    "rejected_line": "Voice note suggestion rejected ({kind})",
    "memory_summary": "Remember (from a voice note): {text}",
    "reply_summary": "Reply to {name} (from a voice note): {text}",
    "trigger": "A voice note recorded on {date}.",
    "reasoning": "A person accepted this suggestion read from their voice note.",
    "if_approved_memory": "The fact is kept and used in later drafts and answers.",
    "if_approved_reply": "The reply is sent to {name}.",
    "question_title": "From a voice note: {text}",
}

SHADOW_JOB_NAMES.update({"voice_note_reading": "Voice notes"})
SHADOW_JOB_DESCRIPTIONS.update(
    {
        "voice_note_reading": (
            "The tasks, notes and replies AI would have suggested from a voice note, compared "
            "with what your team did."
        )
    }
)

from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())

# The AI runs page names this task (every task in tasks.yaml needs a summary label).
AI_RUN_TASK_SUMMARIES.update(
    {"voice_note_read": "Read a voice note", "meeting_notes": "Read a call recording"}
)
