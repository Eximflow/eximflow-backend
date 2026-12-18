"""Purser: conversations and the question -> answer turn (BUILD_PROMPT §8.11, ADR 0058).

A turn never holds a database transaction across a model call:
1. one short transaction stores the person's question and loads what the planner needs
   (history, the skill, confirmed memories, the company and person);
2. the planner runs; each tool call opens its own short tenant transaction; text and tool
   progress are published live on the tenant's stream (`purser.delta` / `purser.tool`, only to
   this person) — ephemeral frames, not domain events;
3. one short transaction stores the answer (citations validated, tool refs, runs, approvals)
   and appends `purser.message.completed`, which the stream replays on reconnect.

Conversations belong to the person who started them; other members of the tenant can't read
them (RLS scopes the tenant, the service scopes the person).
"""

from __future__ import annotations

import builtins
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.ai.purser.language import base_tag, language_rule, resolve
from app.ai.purser.planner import (
    Done,
    PlannerEvent,
    PlannerResult,
    PlannerSettings,
    PurserPlanner,
    TextChunk,
    ToolFinished,
    ToolStarted,
)
from app.ai.purser.tools import RecordRef, permitted_tools
from app.ai.readers.base import UntrustedText, wrap_untrusted
from app.ai.router.router import ModelRouter, RunContext
from app.clients.llm.base import LLMMessage
from app.clients.stream.base import StreamMessage
from app.core import clock, copy
from app.core.ai_features import AIFeature
from app.core.constants import ActorType, MembershipStatus
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.purser_constants import (
    ANSWER_LANGUAGES,
    ConversationStatus,
    PurserMessageStatus,
    PurserRole,
    SkillStatus,
)
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.models.purser import PurserConversation, PurserMessage
from app.repositories.membership import MembershipRepository
from app.repositories.platform_access import CustomRoleRepository
from app.repositories.purser import PurserStoreRepositories, purser_store_repositories
from app.schemas.auth import CurrentUser
from app.schemas.memory import MemoryRead
from app.schemas.purser import (
    AskRequest,
    CitationRead,
    ConversationCreate,
    ConversationDetail,
    ConversationPage,
    ConversationRead,
    PurserMessagePage,
    PurserMessageRead,
)
from app.services import ai_usage_emitters as emit
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_settings_service import purser_allowed
from app.services.ai_usage_service import UsageMeter
from app.services.approval_service import ApprovalSettings
from app.services.auth_service import member_entities, membership_access
from app.services.memory_index import MemoryIndex
from app.services.memory_service import MemoryService
from app.services.purser.toolbox import (
    ModuleDataSource,
    PurserToolbox,
    ToolContext,
)

log = get_logger("purser")

SUBJECT = "purser_conversation"
HISTORY_MESSAGES = 20

type Publisher = Callable[[StreamMessage], Awaitable[None]]
type StoreScope = Callable[[TenantContext], AbstractAsyncContextManager[PurserStoreRepositories]]


@dataclass(frozen=True)
class PurserSettings:
    planner: PlannerSettings = field(default_factory=PlannerSettings)
    memories_in_prompt: int = 8


@dataclass(frozen=True)
class _Prepared:
    conversation_id: uuid.UUID
    history: tuple[LLMMessage, ...]
    untrusted_history: tuple[str, ...]
    prompt_vars: dict[str, str]
    citable: dict[tuple[str, uuid.UUID], RecordRef]
    memory_ids: tuple[uuid.UUID, ...]
    allowlist: tuple[str, ...] | None
    skill_version_id: uuid.UUID | None
    seq: int


def human_ctx(user: CurrentUser) -> TenantContext:
    return TenantContext(
        tenant_id=user.tenant_id,
        actor_type=ActorType.HUMAN,
        actor_id=user.user_id,
        entity_id=user.entity_id,
        entity_scope=user.entity_ids,
    )


# Offered only while Memory and learning is on (ADR 0080).
PROPOSE_MEMORY_TOOL = "propose_memory"


class PurserService:
    def __init__(
        self,
        scope: StoreScope,
        sessions: SessionMaker,
        router: ModelRouter,
        publish: Publisher,
        *,
        settings: PurserSettings | None = None,
        approval_settings: ApprovalSettings | None = None,
        memory_index: MemoryIndex | None = None,
        sources: ModuleDataSource | None = None,
        features: AIFeatureGate | None = None,
    ) -> None:
        self._scope = scope
        # AI switches (ADR 0080): skills and memory each have their own; None = both on (tests).
        self._features = features
        self._sessions = sessions
        self._router = router
        self._publish = publish
        self._settings = settings or PurserSettings()
        self._approval_settings = approval_settings or ApprovalSettings()
        self._memory_index = memory_index
        self._sources = sources

    @classmethod
    def on_sessions(
        cls,
        sessions: SessionMaker,
        router: ModelRouter,
        publish: Publisher,
        *,
        settings: PurserSettings | None = None,
        approval_settings: ApprovalSettings | None = None,
        memory_index: MemoryIndex | None = None,
        sources: ModuleDataSource | None = None,
        features: AIFeatureGate | None = None,
    ) -> PurserService:
        def scope(ctx: TenantContext) -> AbstractAsyncContextManager[PurserStoreRepositories]:
            return purser_store_repositories(ctx, sessions)

        return cls(
            scope,
            sessions,
            router,
            publish,
            settings=settings,
            approval_settings=approval_settings,
            memory_index=memory_index,
            sources=sources,
            features=features,
        )

    async def _feature_on(self, ctx: TenantContext, feature: AIFeature) -> bool:
        return self._features is None or await self._features.enabled(ctx, feature)

    async def _require_skills(self, ctx: TenantContext) -> None:
        if self._features is not None:
            await self._features.require(ctx, AIFeature.SKILLS)

    # ================================================================ conversations

    async def create_conversation(
        self, user: CurrentUser, body: ConversationCreate
    ) -> ConversationRead:
        if body.skill is not None:
            await self._require_skills(human_ctx(user))
        async with self._scope(human_ctx(user)) as r:
            await self._require_role(r, user)
            skill_id: uuid.UUID | None = None
            if body.skill is not None:
                skill = await r.skills.by_name(body.skill)
                if skill is None or skill.active_version_id is None:
                    raise BadRequestError(copy.PURSER["skill_not_active"])
                skill_id = skill.id
            conversation = await r.conversations.add(
                PurserConversation(
                    tenant_id=user.tenant_id,
                    user_id=user.user_id,
                    entity_access=sorted(user.entity_ids) if user.entity_ids is not None else None,
                    access_key=user.purser_access_key,
                    title=body.title,
                    status=ConversationStatus.ACTIVE.value,
                    message_count=0,
                    skill_id=skill_id,
                )
            )
            await r.conversations.refresh(conversation)
            return ConversationRead.model_validate(conversation)

    async def list_conversations(
        self,
        user: CurrentUser,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        include_archived: bool = False,
    ) -> ConversationPage:
        # Owner-scoped rows are exempt from ensure_can_see_archived: members list their own.
        async with self._scope(human_ctx(user)) as r:
            rows, next_cursor = await r.conversations.for_user(
                user.user_id,
                access_key=user.purser_access_key,
                cursor=cursor,
                limit=limit,
                include_archived=include_archived,
            )
            return ConversationPage(
                items=[ConversationRead.model_validate(c) for c in rows], next_cursor=next_cursor
            )

    async def archive_conversation(
        self, user: CurrentUser, conversation_id: uuid.UUID
    ) -> ConversationRead:
        return await self._set_status(user, conversation_id, ConversationStatus.ARCHIVED)

    async def restore_conversation(
        self, user: CurrentUser, conversation_id: uuid.UUID
    ) -> ConversationRead:
        return await self._set_status(user, conversation_id, ConversationStatus.ACTIVE)

    async def _set_status(
        self, user: CurrentUser, conversation_id: uuid.UUID, target: ConversationStatus
    ) -> ConversationRead:
        """Owner only (others see 404); idempotent: already there returns it unchanged."""
        ctx = human_ctx(user)
        archiving = target is ConversationStatus.ARCHIVED
        async with self._scope(ctx) as r:
            conversation = await self._own(r, user, conversation_id, lock=True)
            if conversation.status != target.value:
                before = conversation.status
                conversation.status = target.value
                await r.conversations.flush()
                action = "archived" if archiving else "restored"
                await r.audit.record(
                    ctx,
                    action=f"purser.conversation_{action}",
                    subject_type=SUBJECT,
                    subject_id=conversation.id,
                    summary=copy.PURSER[f"conversation_{action}_summary"],
                    changes={"status": {"from": before, "to": target.value}},
                )
                await r.events.append(
                    ctx,
                    type=f"purser.conversation_{action}",
                    subject_type=SUBJECT,
                    subject_id=conversation.id,
                    payload={"audience_user_ids": [str(user.user_id)]},
                )
            await r.conversations.refresh(conversation)
            return ConversationRead.model_validate(conversation)

    async def get_conversation(
        self, user: CurrentUser, conversation_id: uuid.UUID
    ) -> ConversationDetail:
        async with self._scope(human_ctx(user)) as r:
            conversation = await self._own(r, user, conversation_id)
            messages = await r.messages.for_conversation(conversation.id)
            return ConversationDetail.model_validate(
                {
                    **ConversationRead.model_validate(conversation).model_dump(),
                    "messages": [_message_read(m) for m in messages],
                }
            )

    async def messages(
        self,
        user: CurrentUser,
        conversation_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> PurserMessagePage:
        async with self._scope(human_ctx(user)) as r:
            await self._own(r, user, conversation_id)
            rows, next_cursor = await r.messages.page_for_conversation(
                conversation_id, cursor=cursor, limit=limit
            )
            return PurserMessagePage(
                items=[_message_read(m) for m in rows], next_cursor=next_cursor
            )

    # ================================================================ ask

    async def ask(
        self, user: CurrentUser, conversation_id: uuid.UUID, body: AskRequest
    ) -> PurserMessageRead:
        ctx = human_ctx(user)
        use_memory = await self._feature_on(ctx, AIFeature.MEMORY)
        skills_on = await self._feature_on(ctx, AIFeature.SKILLS)
        prepared = await self._prepare(
            ctx,
            user,
            conversation_id,
            body.content,
            use_memory=use_memory,
            skills_on=skills_on,
            answer_language=body.answer_language,
        )
        answer_id = new_id()
        tools = permitted_tools(user.permissions, prepared.allowlist)
        if not use_memory:
            tools = tuple(t for t in tools if t.name != PROPOSE_MEMORY_TOOL)
        toolbox = PurserToolbox.on_sessions(
            ToolContext(
                ctx=ctx,
                actor=user,
                conversation_id=prepared.conversation_id,
                question=body.content,
                untrusted_history=prepared.untrusted_history,
            ),
            self._sessions,
            approval_settings=self._approval_settings,
            memory_index=self._memory_index,
            sources=self._sources,
            use_memory=use_memory,
        )
        planner = PurserPlanner(self._router, toolbox, tools, settings=self._settings.planner)
        result = PlannerResult()
        seq = 0
        events = planner.run(
            ctx,
            history=prepared.history,
            question=body.content,
            prompt_vars=prepared.prompt_vars,
            citable=prepared.citable,
            meta=RunContext(
                workflow="purser",
                node="planner",
                input_refs={"conversation_id": str(prepared.conversation_id)},
            ),
        )
        async for event in _group_text(events):
            if isinstance(event, (TextChunk, ToolStarted, ToolFinished)):
                async with self._scope(ctx) as current:
                    await self._check_active_turn(current, user)
            if isinstance(event, TextChunk):
                seq += 1
                await self._emit(
                    user,
                    "purser.delta",
                    prepared.conversation_id,
                    {"message_id": str(answer_id), "seq": seq, "text": event.text},
                )
            elif isinstance(event, ToolStarted):
                await self._emit(
                    user,
                    "purser.tool",
                    prepared.conversation_id,
                    {
                        "message_id": str(answer_id),
                        "call_id": event.call_id,
                        "name": event.name,
                        "status": "running",
                        "label": copy.PURSER["tool_started"].format(
                            label=copy.PURSER_TOOL_LABELS.get(event.name, event.name)
                        ),
                    },
                )
            elif isinstance(event, ToolFinished):
                await self._emit(
                    user,
                    "purser.tool",
                    prepared.conversation_id,
                    {
                        "message_id": str(answer_id),
                        "call_id": event.call_id,
                        "name": event.name,
                        "status": event.status.value,
                    },
                )
            elif isinstance(event, Done):
                result = event.result
        result.memory_ids = sorted(
            {*result.memory_ids, *(m for m in prepared.memory_ids if _cited(result, "memory", m))}
        )
        return await self._store_answer(ctx, user, prepared, answer_id, result)

    async def _prepare(
        self,
        ctx: TenantContext,
        user: CurrentUser,
        conversation_id: uuid.UUID,
        question: str,
        *,
        use_memory: bool = True,
        skills_on: bool = True,
        answer_language: str | None = None,
    ) -> _Prepared:
        async with self._scope(ctx) as r:
            conversation = await self._own(r, user, conversation_id, lock=True)
            await self._require_role(r, user)
            if answer_language is not None and base_tag(answer_language) not in ANSWER_LANGUAGES:
                raise UnprocessableError(
                    copy.PURSER["answer_language_unsupported"],
                    details={
                        "code": "answer_language_unsupported",
                        "supported": sorted(ANSWER_LANGUAGES),
                    },
                )
            if conversation.status == ConversationStatus.ARCHIVED.value:
                raise ConflictError(
                    copy.PURSER["conversation_archived"],
                    details={"code": "conversation_archived"},
                )
            earlier = await r.messages.for_conversation(conversation.id, last=HISTORY_MESSAGES)
            seq = (earlier[-1].seq if earlier else 0) + 1
            now = clock.now()
            await r.messages.add(
                PurserMessage(
                    tenant_id=user.tenant_id,
                    conversation_id=conversation.id,
                    seq=seq,
                    role=PurserRole.USER.value,
                    content=question,
                    status=PurserMessageStatus.COMPLETE.value,
                    tool_calls=[],
                    citations=[],
                    rejected_citations=[],
                    ai_run_ids=[],
                    approval_ids=[],
                    memory_ids=[],
                )
            )
            conversation.message_count += 1
            conversation.last_message_at = now
            if conversation.title is None:
                conversation.title = " ".join(question.split())[:200]
            await r.conversations.flush()

            allowlist: tuple[str, ...] | None = None
            skill_text = ""
            skill_version_id: uuid.UUID | None = None
            if conversation.skill_id is not None:
                if not skills_on and self._features is not None:
                    await self._features.require(ctx, AIFeature.SKILLS)
                skill = await r.skills.get(conversation.skill_id)
                version = (
                    await r.skill_versions.get(skill.active_version_id)
                    if skill is not None and skill.active_version_id is not None
                    else None
                )
                if skill is None or version is None or version.status != SkillStatus.ACTIVE:
                    raise BadRequestError(copy.PURSER["skill_not_active"])
                allowlist = tuple(version.tool_allowlist)
                skill_version_id = version.id
                skill_text = f"Skill: {skill.name}\n{version.prompt_template}"

            memory = MemoryService(
                ctx,
                r.memory,
                r.parties,
                r.products,
                r.audit,
                r.events,
                index=self._memory_index,
            )
            memories = (
                await memory.retrieve(question, None, limit=self._settings.memories_in_prompt)
                if use_memory
                else []
            )
            tenant = await r.tenants.get(user.tenant_id)
            user_name = await r.lookups.user_name(user.user_id)
            member_locale = await r.lookups.user_locale(user.user_id)
            scope_names = await r.lookups.party_names(
                [m.scope_id for m in memories if m.scope == "party" and m.scope_id]
            )
        tz_name = tenant.timezone if tenant else "UTC"
        try:
            today = now.astimezone(ZoneInfo(tz_name)).date()
        except (ZoneInfoNotFoundError, ValueError):
            today = now.date()
        history, untrusted = _history(earlier)
        return _Prepared(
            conversation_id=conversation_id,
            history=history,
            untrusted_history=untrusted,
            prompt_vars={
                "company_name": tenant.name if tenant else "your company",
                "today": today.isoformat(),
                "time_zone": tz_name,
                "user_name": user_name or "a team member",
                "user_role": user.role.value,
                "memories": _memory_lines(memories, scope_names),
                "skill": skill_text,
                "language_rule": language_rule(
                    resolve(answer_language, member_locale, tenant.locale if tenant else None)
                ),
            },
            citable={("memory", m.id): RecordRef("memory", m.id, _short(m.text)) for m in memories},
            memory_ids=tuple(m.id for m in memories),
            allowlist=allowlist,
            skill_version_id=skill_version_id,
            seq=seq,
        )

    async def _store_answer(
        self,
        ctx: TenantContext,
        user: CurrentUser,
        prepared: _Prepared,
        answer_id: uuid.UUID,
        result: PlannerResult,
    ) -> PurserMessageRead:
        checked = result.checked
        async with self._scope(ctx) as r:
            # The question was accepted before any archive, so the answer is stored even if the
            # conversation was archived in flight; status is left as it is.
            conversation = await self._own(r, user, prepared.conversation_id, lock=True)
            await self._check_active_turn(r, user)
            earlier = await r.messages.for_conversation(conversation.id, last=1)
            seq = (earlier[-1].seq if earlier else prepared.seq) + 1
            message = await r.messages.add(
                PurserMessage(
                    id=answer_id,
                    tenant_id=user.tenant_id,
                    conversation_id=conversation.id,
                    seq=seq,
                    role=PurserRole.ASSISTANT.value,
                    content=result.text,
                    status=result.status.value,
                    stop_reason=result.stop_reason.value if result.stop_reason else None,
                    tool_calls=[t.as_json() for t in result.tools],
                    citations=[c.as_json() for c in checked.citations] if checked else [],
                    rejected_citations=list(checked.rejected) if checked else [],
                    read_untrusted=result.read_untrusted,
                    ai_run_ids=list(result.ai_run_ids),
                    approval_ids=list(result.approval_ids),
                    memory_ids=list(result.memory_ids),
                    skill_version_id=prepared.skill_version_id,
                )
            )
            conversation.message_count += 1
            conversation.last_message_at = clock.now()
            await r.conversations.flush()
            await r.messages.refresh(message)
            await r.events.append(
                ctx,
                type="purser.message.completed",
                subject_type=SUBJECT,
                subject_id=conversation.id,
                payload={
                    "audience_user_ids": [str(user.user_id)],
                    "message_id": str(message.id),
                    "status": message.status,
                    "approval_ids": [str(a) for a in result.approval_ids],
                    "cost_usd": format(result.cost_usd.quantize(Decimal("0.00000001")), "f"),
                },
            )
            if message.status == PurserMessageStatus.COMPLETE.value:
                # A completed turn is one question (ADR 0214); stopped or failed ones are free.
                await emit.assistant_question(
                    UsageMeter.on(ctx, r.messages.db),
                    answer_id=message.id,
                    conversation_id=conversation.id,
                    ai_run_ids=result.ai_run_ids,
                )
            return _message_read(message)

    # ================================================================ helpers

    async def _check_active_turn(self, r: PurserStoreRepositories, user: CurrentUser) -> None:
        """Re-read access after model waits before exposing any more of the answer."""
        db = r.conversations.db
        member = await MembershipRepository(db).get_by_user(user.user_id)
        if (
            member is None
            or member.id != user.membership_id
            or member.status != MembershipStatus.ACTIVE
            or member.role != user.role
        ):
            raise NotFoundError(copy.PURSER["conversation_not_found"])
        scope, _ = await member_entities(db, member)
        policy, _ = await membership_access(CustomRoleRepository(db), member)
        if (
            scope != user.entity_ids
            or not user.permissions.issubset(policy.permissions)
            or policy.hidden != user.hidden_fields
        ):
            raise NotFoundError(copy.PURSER["conversation_not_found"])
        await self._require_role(r, user)

    async def _require_role(self, r: PurserStoreRepositories, user: CurrentUser) -> None:
        """#655: the workspace may restrict Purser to some roles (`purser_roles`)."""
        if not purser_allowed(await r.ai_settings.current(), user):
            raise PermissionDeniedError(
                copy.PURSER["not_enabled_for_role"],
                details={"code": "purser_not_enabled_for_role"},
            )

    async def _own(
        self,
        r: PurserStoreRepositories,
        user: CurrentUser,
        conversation_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> PurserConversation:
        conversation = await r.conversations.get_for_user(
            conversation_id, user.user_id, access_key=user.purser_access_key, lock=lock
        )
        if conversation is None:
            raise NotFoundError(copy.PURSER["conversation_not_found"])
        return conversation

    async def _emit(
        self, user: CurrentUser, type_: str, conversation_id: uuid.UUID, payload: dict[str, object]
    ) -> None:
        """Live frames for this person only; best effort (the stored answer is the truth)."""
        try:
            await self._publish(
                StreamMessage(
                    id=new_id(),
                    tenant_id=user.tenant_id,
                    type=type_,
                    subject_type=SUBJECT,
                    subject_id=conversation_id,
                    actor_type=ActorType.AI.value,
                    actor_id=None,
                    created_at=clock.now(),
                    payload={**payload, "audience_user_ids": [str(user.user_id)]},
                )
            )
        except Exception as exc:  # noqa: BLE001 - streaming is best effort
            log.warning("purser_stream_publish_failed", error=type(exc).__name__)


def _history(
    messages: Sequence[PurserMessage],
) -> tuple[tuple[LLMMessage, ...], tuple[str, ...]]:
    """Earlier turns as text. An answer that read untrusted content is passed back wrapped as
    untrusted data (it may quote outside text), and returned so drafts can be scanned against it
    (ADR 0059). The question being asked is not included (the planner adds it)."""
    out: builtins.list[LLMMessage] = []
    untrusted: builtins.list[str] = []
    nonce = secrets.token_hex(8)
    for m in messages:
        if not m.content.strip():
            continue
        if m.role == PurserRole.USER.value:
            out.append(LLMMessage.user(m.content))
        elif m.read_untrusted:
            untrusted.append(m.content)
            wrapped = wrap_untrusted(UntrustedText(m.content, source="earlier_answer"), nonce)
            out.append(LLMMessage.assistant(f"{copy.PURSER['earlier_answer']}:\n{wrapped}"))
        else:
            out.append(LLMMessage.assistant(m.content))
    return tuple(out), tuple(untrusted)


def _memory_lines(memories: Sequence[MemoryRead], party_names: dict[uuid.UUID, str]) -> str:
    if not memories:
        return "(none yet)"
    lines = []
    for m in memories:
        about: str = m.scope.value
        if m.scope == "party" and m.scope_id is not None:
            about = f"party {party_names.get(m.scope_id, m.scope_id)}"
        elif m.scope_key:
            about = f"{m.scope} {m.scope_key}"
        lines.append(f"- [[memory:{m.id}]] ({about}) {m.text}")
    return "\n".join(lines)


def _cited(result: PlannerResult, kind: str, record_id: uuid.UUID) -> bool:
    return bool(result.checked) and any(
        c.type == kind and c.id == record_id
        for c in (result.checked.citations if result.checked else ())
    )


def _short(text: str, limit: int = 120) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _message_read(m: PurserMessage) -> PurserMessageRead:
    return PurserMessageRead.model_validate(
        {
            "id": m.id,
            "conversation_id": m.conversation_id,
            "seq": m.seq,
            "role": m.role,
            "content": m.content,
            "status": m.status,
            "stop_reason": m.stop_reason,
            "tool_calls": m.tool_calls,
            "citations": [CitationRead.model_validate(c) for c in m.citations],
            "read_untrusted": m.read_untrusted,
            "approval_ids": m.approval_ids,
            "memory_ids": m.memory_ids,
            "created_at": m.created_at,
        }
    )


async def _group_text(events: AsyncIterator[PlannerEvent]) -> AsyncIterator[PlannerEvent]:
    # Send the first fragment immediately. Group bursts before the access check,
    # flushing before tools and completion so the original event order survives.
    pending = ""
    last = None
    async for item in events:
        if isinstance(item, TextChunk):
            pending += item.text
            if last is not None and len(pending) < 128 and time.monotonic() - last < 0.12:
                continue
            yield TextChunk(pending)
            pending = ""
            last = time.monotonic()
        else:
            if pending:
                yield TextChunk(pending)
                pending = ""
            last = None
            yield item
    if pending:
        yield TextChunk(pending)
