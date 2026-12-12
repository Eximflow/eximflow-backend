"""Purser on the owner's WhatsApp and the daily brief (#130), on the `ai_fast` queue.

- `eximflow.owner_purser.answer`: one text from a member's linked number (queued by the owner
  WhatsApp webhook), or one of their transcribed voice notes (`voice_note_id`), answered by Purser.
  Idempotent: the reply's outbox key is checked before any model call.
- `eximflow.owner_purser.daily_brief`: one member's brief for one local date (queued by the
  `owner_whatsapp.daily_brief` timer). Idempotent by the brief's outbox key.
"""

from __future__ import annotations

import uuid
from contextlib import AbstractAsyncContextManager

from app.ai.purser.planner import PlannerSettings
from app.ai.router.factory import build_model_router
from app.ai.router.router import ModelRouter
from app.clients.embeddings.factory import get_embeddings
from app.clients.vectors.factory import get_vector_store
from app.core import tenancy
from app.core.config import get_settings
from app.core.exceptions import ConfigError
from app.core.owner_purser_constants import DAILY_BRIEF_TASK, OWNER_PURSER_TASK
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.db.vectors import VectorRepository
from app.repositories.ai_run import AIRunRepositories, ai_run_repositories
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_run_service import AIRunService
from app.services.approval_service import ApprovalSettings
from app.services.daily_brief_service import DailyBriefService
from app.services.memory_index import MemoryIndex
from app.services.owner_purser_service import OwnerPurserService
from app.services.purser.sources import ModuleSources
from app.services.purser_service import PurserSettings
from app.workers.base import TenantTask
from app.workers.celery_app import celery_app
from app.workers.runner import run_async
from app.workers.tasks import session_factory


def _router(db: SessionMaker) -> ModelRouter:
    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, db)

    return build_model_router(AIRunService(scope))


def _memory_index() -> MemoryIndex | None:
    try:
        embeddings = get_embeddings()
    except ConfigError:
        return None
    return MemoryIndex(VectorRepository(get_vector_store()), embeddings)


def build_owner_purser(sessions: SessionMaker | None = None) -> OwnerPurserService:
    db = sessions or session_factory()
    settings = get_settings()
    return OwnerPurserService(
        db,
        _router(db),
        web_app_url=settings.web_app_url,
        features=AIFeatureGate.on(db),
        settings=PurserSettings(
            planner=PlannerSettings(
                max_steps=settings.purser_max_steps,
                max_turn_cost_usd=settings.purser_max_turn_cost_usd,
            )
        ),
        approval_settings=ApprovalSettings.from_config(),
        memory_index=_memory_index(),
        sources=ModuleSources(db),
    )


def build_daily_brief(sessions: SessionMaker | None = None) -> DailyBriefService:
    db = sessions or session_factory()
    return DailyBriefService(db, _router(db), features=AIFeatureGate.on(db))


@celery_app.task(base=TenantTask, name=OWNER_PURSER_TASK)
def answer_owner_message(
    user_id: str | None = None,
    user_channel_id: str | None = None,
    message_key: str | None = None,
    text: str | None = None,
    voice_note_id: str | None = None,
) -> str:
    service = build_owner_purser()
    ctx = tenancy.current()
    if voice_note_id is not None:
        return run_async(service.answer_voice_note(ctx, uuid.UUID(voice_note_id))).value
    if not (user_id and user_channel_id and message_key):
        return "ignored"
    return run_async(
        service.answer(
            ctx,
            user_id=uuid.UUID(user_id),
            user_channel_id=uuid.UUID(user_channel_id),
            message_key=message_key,
            text=text or "",
        )
    ).value


@celery_app.task(base=TenantTask, name=DAILY_BRIEF_TASK)
def send_daily_brief(membership_id: str, day: str) -> str:
    result = run_async(
        build_daily_brief().send(tenancy.current(), membership_id=uuid.UUID(membership_id), day=day)
    )
    return result.outcome.value


__all__ = ["answer_owner_message", "build_daily_brief", "build_owner_purser", "send_daily_brief"]
