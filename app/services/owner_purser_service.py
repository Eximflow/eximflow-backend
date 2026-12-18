"""Purser on the member's own WhatsApp (#130, AG3.4; ADR 0058/0059, ADR 0210 §7).

A text from a linked number (the owner WhatsApp webhook, #124) or the transcript of the member's
own voice note becomes one Purser turn, answered on WhatsApp:

1. **Member**: the live verified link must still be the member's and point at this workspace;
   the member is resolved as the web would (role, custom role, entities: `member_actor`), so tools
   see only what they may see in this workspace (RLS + the toolbox's permission checks).
2. **Switches**: Purser off (or AI off, or not enabled for the member's role, #655) answers "AI
   answers are off" at most once a day per number (outbox key per local date) and calls no model.
3. **Conversation**: one per member-channel. Its id is derived from the workspace and the link
   (`bound_conversation_id`), created under an advisory lock, reopened if the member archived it
   in the app; a new number starts a new one.
4. **Turn**: the normal planner with the built-in `owner_whatsapp` skill (read tools +
   `draft_message`). The taint rule holds as in the app: after an untrusted read no tool runs in
   that turn, and earlier answers that read untrusted text come back wrapped as data. Drafts are
   approvals flagged `chat_draft` (and `voice_origin` for a voice note); nothing is sent.
5. **Reply**: citations become numbered record links (only records a tool returned); the prose is
   at most `ANSWER_MAX_CHARS`. Queued through the outbox (hard rule 4) under a key per inbound
   message, which is also checked before any model call, so a redelivered task answers once.

No transaction is held across a model call (each step opens its own).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import JsonValue

from app.ai.purser.citations import MARKER
from app.ai.purser.planner import Done, PlannerResult, PurserPlanner
from app.ai.purser.skills import BuiltinSkill
from app.ai.purser.skills.owner_whatsapp import OWNER_WHATSAPP_SKILL
from app.ai.purser.tools import RecordRef, permitted_tools
from app.ai.router.router import ModelRouter, RunContext
from app.clients.queue.base import TaskQueue
from app.clients.stream.base import StreamMessage
from app.core import channel_hold, clock
from app.core.ai_features import AIFeature
from app.core.approval_constants import RiskFlag
from app.core.constants import ActorType, TaskQueueName
from app.core.copy.owner_purser import OWNER_PURSER
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.owner_channel_constants import VoiceNoteOrigin, VoiceNoteStatus
from app.core.owner_purser_constants import (
    ANSWER_MAX_CHARS,
    ANSWER_MAX_LINKS,
    OWNER_PURSER_TASK,
    bound_conversation_id,
)
from app.core.owner_whatsapp_constants import (
    ALERT_TEXT_MAX,
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    OwnerTemplate,
    OwnerWhatsAppPurpose,
)
from app.core.purser_constants import ConversationStatus
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.audit import DomainEvent
from app.models.purser import PurserConversation
from app.repositories import event_hooks
from app.repositories.ai_workspace_settings import AIWorkspaceSettingsRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.event_hooks import HookScope
from app.repositories.owner_channel import OwnerChannelDirectory, UserChannelRepository
from app.repositories.owner_purser import OwnerPurserRepository
from app.repositories.purser import (
    PurserConversationRepository,
    purser_store_repositories,
    purser_tool_repositories,
)
from app.repositories.reliability import OutboxRepository
from app.repositories.voice_note import VoiceNoteRepository
from app.schemas.auth import CurrentUser
from app.schemas.purser import PurserMessageRead
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_settings_service import purser_allowed
from app.services.approval_service import ApprovalSettings
from app.services.memory_index import MemoryIndex
from app.services.phone_approval_service import member_actor
from app.services.purser.toolbox import ModuleDataSource, PurserToolbox, ToolContext
from app.services.purser_service import PurserService, PurserSettings, human_ctx

log = get_logger("owner_purser")

# Web app paths of records an answer may link to (others are named without a link).
RECORD_PATHS: dict[str, str] = {
    "shipment": "/shipments/{id}",
    "party": "/parties/{id}",
    "invoice": "/payments/invoices/{id}",
    # No detail page in the web app yet: the list.
    "approval": "/approvals",
    "document": "/documents",
}
_SPACES = re.compile(r"[ \t]+")
_BLANK_LINES = re.compile(r"\n{3,}")


class AnswerOutcome(StrEnum):
    ANSWERED = "answered"
    DUPLICATE = "duplicate"
    IGNORED = "ignored"
    OFF = "off"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:40]


def reply_key(message_key: str) -> str:
    """Outbox key of the answer to one inbound message (or voice note)."""
    return f"owner-purser:{_digest(message_key)}"


def notice_key(user_channel_id: uuid.UUID, day: str) -> str:
    """Outbox key of the "AI answers are off" notice: one per number per local day."""
    return f"owner-purser-off:{user_channel_id}:{day}"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def channel_text(text: str, citations: Sequence[RecordRef], web_app_url: str) -> str:
    """The answer as WhatsApp text: each `[[type:id]]` marker of a cited record becomes `[n]`,
    and `[n] label: link` lines follow the prose. A marker no tool returned was already removed
    by the citation check; one that is still unknown here is dropped. Prose is at most
    `ANSWER_MAX_CHARS`; the whole text at most `ALERT_TEXT_MAX`."""
    by_key = {(c.type, str(c.id).lower()): c for c in citations}
    numbered: dict[tuple[str, str], int] = {}
    order: list[RecordRef] = []

    def marker(match: re.Match[str]) -> str:
        key = (match.group(1), match.group(2).lower())
        ref = by_key.get(key)
        if ref is None:
            return ""
        if key not in numbered:
            numbered[key] = len(order) + 1
            order.append(ref)
        return f"[{numbered[key]}]"

    prose = MARKER.sub(marker, text)
    prose = "\n".join(_SPACES.sub(" ", line).strip() for line in prose.splitlines())
    prose = _BLANK_LINES.sub("\n\n", prose).strip()
    prose = re.sub(r" +([.,;:!?])", r"\1", prose)
    prose = _clip(prose or OWNER_PURSER["no_answer"], ANSWER_MAX_CHARS)
    out = prose
    base = web_app_url.rstrip("/")
    for n, ref in enumerate(order[:ANSWER_MAX_LINKS], start=1):
        path = RECORD_PATHS.get(ref.type)
        label = _clip(" ".join(ref.label.split()), 80)
        line = (
            f"[{n}] "
            + OWNER_PURSER["link_line"].format(label=label, url=base + path.format(id=ref.id))
            if path
            else f"[{n}] {label}"
        )
        joined = f"{out}\n{line}" if out != prose else f"{out}\n\n{line}"
        if len(joined) > ALERT_TEXT_MAX:
            break
        out = joined
    return out


def local_day(now: datetime, *zones: str | None) -> str:
    """Today's date in the first known zone (else UTC), as an ISO date."""
    for name in zones:
        if not name:
            continue
        try:
            return now.astimezone(ZoneInfo(name)).date().isoformat()
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return now.date().isoformat()


# ---------------------------------------------------------------- the turn


@dataclass
class ChannelToolbox(PurserToolbox):
    """Purser's toolbox for a channel turn: drafts from a voice note also carry `voice_origin`
    (a person checks what was understood)."""

    voice: bool = field(default=False)

    def _risk_flags(self) -> list[str]:
        flags = super()._risk_flags()
        if self.voice:
            flags.append(RiskFlag.VOICE_ORIGIN.value)
        return flags


async def _no_stream(message: StreamMessage) -> None:
    """Nobody watches a WhatsApp turn live; the stored answer and its event are the record."""
    return None


class ChannelTurn(PurserService):
    """One Purser turn with a built-in skill, outside the web chat (no live frames)."""

    async def run_turn(
        self,
        user: CurrentUser,
        conversation_id: uuid.UUID,
        question: str,
        *,
        skill: BuiltinSkill,
        voice: bool = False,
    ) -> PurserMessageRead:
        ctx = human_ctx(user)
        use_memory = await self._feature_on(ctx, AIFeature.MEMORY)
        prepared = await self._prepare(ctx, user, conversation_id, question, use_memory=use_memory)
        prepared = replace(
            prepared,
            allowlist=skill.tool_allowlist,
            prompt_vars={**prepared.prompt_vars, "skill": skill.prompt_text},
        )
        tools = permitted_tools(user.permissions, prepared.allowlist)
        sessions = self._sessions
        toolbox = ChannelToolbox(
            ToolContext(
                ctx=ctx,
                actor=user,
                conversation_id=prepared.conversation_id,
                question=question,
                untrusted_history=prepared.untrusted_history,
            ),
            lambda c: purser_tool_repositories(c, sessions),
            approval_settings=self._approval_settings,
            memory_index=self._memory_index,
            sources=self._sources,
            use_memory=use_memory,
            voice=voice,
        )
        planner = PurserPlanner(self._router, toolbox, tools, settings=self._settings.planner)
        result = PlannerResult()
        async for event in planner.run(
            ctx,
            history=prepared.history,
            question=question,
            prompt_vars=prepared.prompt_vars,
            citable=prepared.citable,
            meta=RunContext(
                workflow="purser",
                node=skill.name,
                input_refs={"conversation_id": str(prepared.conversation_id)},
            ),
        ):
            if isinstance(event, Done):
                result = event.result
        cited = (
            {c.id for c in result.checked.citations if c.type == "memory"}
            if result.checked
            else set()
        )
        result.memory_ids = sorted(
            {*result.memory_ids, *(m for m in prepared.memory_ids if m in cited)}
        )
        return await self._store_answer(ctx, user, prepared, new_id(), result)


# ---------------------------------------------------------------- the service


@dataclass(frozen=True)
class _Member:
    user: CurrentUser
    user_channel_id: uuid.UUID
    address: str
    day: str
    queued: bool
    purser_allowed: bool


class OwnerPurserService:
    def __init__(
        self,
        sessions: SessionMaker,
        router: ModelRouter,
        *,
        web_app_url: str,
        features: AIFeatureGate | None = None,
        settings: PurserSettings | None = None,
        approval_settings: ApprovalSettings | None = None,
        memory_index: MemoryIndex | None = None,
        sources: ModuleDataSource | None = None,
        skill: BuiltinSkill = OWNER_WHATSAPP_SKILL,
    ) -> None:
        self._sessions = sessions
        self._features = features
        self._web_app_url = web_app_url
        self._skill = skill
        self._turn = ChannelTurn(
            lambda ctx: purser_store_repositories(ctx, sessions),
            sessions,
            router,
            _no_stream,
            settings=settings,
            approval_settings=approval_settings,
            memory_index=memory_index,
            sources=sources,
            features=features,
        )

    async def answer(
        self,
        ctx: TenantContext,
        *,
        user_id: uuid.UUID,
        user_channel_id: uuid.UUID,
        message_key: str,
        text: str,
        voice: bool = False,
    ) -> AnswerOutcome:
        """Answer one message from the member's linked number in `ctx`'s workspace."""
        if channel_hold.blocked("whatsapp"):
            return AnswerOutcome.OFF
        question = text.strip()
        key = reply_key(message_key)
        member = await self._member(ctx, user_id, user_channel_id, key)
        if member is None or not question:
            return AnswerOutcome.IGNORED
        if member.queued:
            return AnswerOutcome.DUPLICATE
        hctx = human_ctx(member.user)
        if self._features is not None and not await self._features.enabled(hctx, AIFeature.PURSER):
            await self._notice(ctx, member, "ai_off")
            return AnswerOutcome.OFF
        if not member.purser_allowed:
            await self._notice(ctx, member, "role_off")
            return AnswerOutcome.OFF
        conversation_id = await self._bind(member)
        answer = await self._turn.run_turn(
            member.user, conversation_id, question, skill=self._skill, voice=voice
        )
        refs = [RecordRef(c.type, c.id, c.label) for c in answer.citations]
        await self._reply(ctx, member, channel_text(answer.content, refs, self._web_app_url), key)
        log.info(
            "owner_purser_answered",
            conversation_id=str(conversation_id),
            status=answer.status.value,
            voice=voice,
        )
        return AnswerOutcome.ANSWERED

    async def answer_voice_note(
        self, ctx: TenantContext, voice_note_id: uuid.UUID
    ) -> AnswerOutcome:
        """Answer the member's own transcribed WhatsApp voice note (drafts carry
        `voice_origin`). A party's note, or one not transcribed yet, is not a question."""
        if channel_hold.blocked("whatsapp"):
            return AnswerOutcome.OFF
        async with tenant_session(ctx, self._sessions) as s:
            note = await VoiceNoteRepository(s).get_note(voice_note_id)
            if (
                note is None
                or note.origin != VoiceNoteOrigin.OWNER_WHATSAPP.value
                or note.untrusted
                or note.archived_at is not None
                or note.status != VoiceNoteStatus.TRANSCRIBED.value
                or note.recorded_by_membership_id is None
            ):
                return AnswerOutcome.IGNORED
            text = str((note.transcript or {}).get("text") or "")
            membership = await ApprovalRepositories.on(s).memberships.get(
                note.recorded_by_membership_id
            )
            if membership is None:
                return AnswerOutcome.IGNORED
            link = await UserChannelRepository(s).live_for_user(membership.user_id)
            if link is None or link.verified_at is None:
                return AnswerOutcome.IGNORED
            user_id, link_id = membership.user_id, link.id
        return await self.answer(
            ctx,
            user_id=user_id,
            user_channel_id=link_id,
            message_key=f"voice-note:{voice_note_id}",
            text=text,
            voice=True,
        )

    # ------------------------------------------------------------ steps

    async def _member(
        self, ctx: TenantContext, user_id: uuid.UUID, user_channel_id: uuid.UUID, key: str
    ) -> _Member | None:
        system = TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)
        async with tenant_session(system, self._sessions) as s:
            link = await UserChannelRepository(s).get(user_channel_id)
            if (
                link is None
                or link.user_id != user_id
                or link.verified_at is None
                or link.revoked_at is not None
                or link.address is None  # erased (#1076); only revoked rows can be
                or link.active_tenant_id != ctx.tenant_id
            ):
                return None
            directory = OwnerChannelDirectory(s)
            membership_id = await directory.active_membership(user_id)
            repos = ApprovalRepositories.on(s)
            membership = await repos.memberships.get(membership_id) if membership_id else None
            user = await member_actor(repos, membership) if membership is not None else None
            if user is None:
                return None
            target = (await directory.whatsapp_targets([user_id])).get(user_id)
            settings = await AIWorkspaceSettingsRepository(s).current()
            return _Member(
                user=user,
                user_channel_id=link.id,
                address=link.address,
                day=local_day(
                    clock.now(),
                    target.timezone if target else None,
                    target.user_timezone if target else None,
                ),
                queued=await OwnerPurserRepository(s).queued(key),
                purser_allowed=purser_allowed(settings, user),
            )

    async def _bind(self, member: _Member) -> uuid.UUID:
        """The member-channel's conversation: created once, reopened if archived."""
        user = member.user
        conversation_id = bound_conversation_id(user.tenant_id, member.user_channel_id)
        if user.entity_ids is not None:
            scope_key = ",".join(map(str, sorted(user.entity_ids)))
            conversation_id = uuid.uuid5(conversation_id, scope_key)
        archived = False
        async with tenant_session(human_ctx(user), self._sessions) as s:
            await OwnerPurserRepository(s).lock(f"owner-purser:{conversation_id}")
            conversations = PurserConversationRepository(s)
            conversation = await conversations.get_for_user(
                conversation_id, user.user_id, access_key=user.purser_access_key
            )
            if conversation is None and await conversations.get(conversation_id) is not None:
                conversation_id = uuid.uuid5(conversation_id, user.purser_access_key)
                conversation = await conversations.get_for_user(
                    conversation_id, user.user_id, access_key=user.purser_access_key
                )
            if conversation is None:
                await conversations.add(
                    PurserConversation(
                        id=conversation_id,
                        tenant_id=user.tenant_id,
                        user_id=user.user_id,
                        entity_access=sorted(user.entity_ids)
                        if user.entity_ids is not None
                        else None,
                        access_key=user.purser_access_key,
                        title=OWNER_PURSER["conversation_title"],
                        status=ConversationStatus.ACTIVE.value,
                        message_count=0,
                    )
                )
            else:
                archived = conversation.status == ConversationStatus.ARCHIVED.value
        if archived:
            await self._turn.restore_conversation(user, conversation_id)
        return conversation_id

    async def _reply(self, ctx: TenantContext, member: _Member, text: str, key: str) -> None:
        async with tenant_session(ctx, self._sessions) as s:
            await OutboxRepository(s).enqueue(
                tenant_id=ctx.tenant_id,
                kind=OWNER_WHATSAPP_SEND_KIND,
                payload={
                    "purpose": OwnerWhatsAppPurpose.REPLY.value,
                    "user_channel_id": str(member.user_channel_id),
                    "user_id": str(member.user.user_id),
                    "to": member.address,
                    "template": OwnerTemplate.ALERT.value,
                    "params": [OWNER_PURSER["reply_title"], text[:1024]],
                    "text": text[:ALERT_TEXT_MAX],
                },
                idempotency_key=key,
                now=clock.now(),
                subject_type=OWNER_WHATSAPP_SUBJECT,
                subject_id=member.user_channel_id,
            )

    async def _notice(self, ctx: TenantContext, member: _Member, which: str) -> None:
        await self._reply(
            ctx, member, OWNER_PURSER[which], notice_key(member.user_channel_id, member.day)
        )


# ---------------------------------------------------------------- voice notes (event hook)

VOICE_HOOK_NAME = "owner_purser_voice_notes"
VOICE_EVENTS = frozenset({"voice_note.transcribed"})
_voice_queue: Callable[[], TaskQueue] | None = None


def _queue() -> TaskQueue:
    if _voice_queue is not None:
        return _voice_queue()
    from app.clients.queue.factory import get_task_queue

    return get_task_queue()


async def queue_voice_question(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> bool:
    if channel_hold.blocked("whatsapp"):
        return False
    """The member's own WhatsApp voice note was transcribed: once this commits, queue Purser's
    answer to it (`voice_origin` drafts). A party's note, an app upload or an untrusted one is
    not a question for Purser. Returns whether a task was queued."""
    if event.subject_id is None:
        return False
    note = await scope.repo(VoiceNoteRepository).get_note(event.subject_id)
    if (
        note is None
        or note.origin != VoiceNoteOrigin.OWNER_WHATSAPP.value
        or note.untrusted
        or note.recorded_by_membership_id is None
    ):
        return False
    task_ctx = TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)
    payload: dict[str, JsonValue] = {"voice_note_id": str(note.id)}

    async def enqueue() -> None:
        await _queue().enqueue(OWNER_PURSER_TASK, task_ctx, payload, queue=TaskQueueName.AI_FAST)

    scope.repo(OwnerPurserRepository).after_commit(enqueue)
    return True


async def _voice_hook(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> None:
    await queue_voice_question(scope, ctx, event)


def install(queue: Callable[[], TaskQueue] | None = None) -> None:
    """Called with the notification hooks at app and worker start-up (idempotent). `queue` is
    for tests; the default is the Celery queue."""
    global _voice_queue
    _voice_queue = queue
    event_hooks.register(VOICE_HOOK_NAME, VOICE_EVENTS, _voice_hook)


__all__ = [
    "RECORD_PATHS",
    "AnswerOutcome",
    "ChannelToolbox",
    "ChannelTurn",
    "OwnerPurserService",
    "channel_text",
    "install",
    "local_day",
    "notice_key",
    "queue_voice_question",
    "reply_key",
]
