"""Regulatory watch tasks (#169, ADR 0269), enqueued by the `regwatch.*` timers.

`check_source`: fetch one watched page and detect a change (AI on or off). `collect`: poll one
batch step and move the pipeline on. Both run in the platform workspace and are idempotent (a
stored copy is keyed by hash, a step's results are recorded once, proposals once per snapshot).
"""

from __future__ import annotations

import uuid
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Any

from app.ai.router.factory import build_model_router
from app.clients.storage.factory import get_storage
from app.clients.web_fetch.factory import get_web_fetcher
from app.core.config import get_settings
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.repositories.ai_run import AIRunRepositories, ai_run_repositories
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_run_service import AIRunService
from app.services.regwatch import CHECK_TASK, COLLECT_TASK
from app.services.regwatch.extract import RegWatchAI
from app.services.regwatch.fetch import RegWatchChecker
from app.workers.base import TenantTask
from app.workers.celery_app import celery_app
from app.workers.runner import run_async
from app.workers.tasks import session_factory


def build_regwatch_ai(sessions: SessionMaker | None = None) -> RegWatchAI:
    db = sessions or session_factory()

    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, db)

    return RegWatchAI(
        db,
        build_model_router(AIRunService(scope)),
        get_storage(),
        AIFeatureGate.on(db),
        collect_delay=timedelta(minutes=get_settings().regwatch_collect_delay_minutes),
    )


def build_regwatch_checker(sessions: SessionMaker | None = None) -> RegWatchChecker:
    db = sessions or session_factory()
    return RegWatchChecker(db, get_web_fetcher(), get_storage(), build_regwatch_ai(db))


@celery_app.task(base=TenantTask, name=CHECK_TASK)
def check_source(source_id: str) -> str:
    return run_async(build_regwatch_checker().check(uuid.UUID(source_id))).status


@celery_app.task(base=TenantTask, name=COLLECT_TASK)
def collect(snapshot_id: str, payload: dict[str, Any]) -> str:
    return run_async(build_regwatch_ai().collect(uuid.UUID(snapshot_id), payload))
