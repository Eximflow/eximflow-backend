from __future__ import annotations

from fastapi import Depends

from app.ai.readers.hs_rank import HsRankReader
from app.ai.router.router import ModelRouter
from app.api.deps.base import get_ai_router, get_session_factory, get_tenant_context
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.repositories.hs_classification import hs_suggestion_scope
from app.services.hs_suggestion_service import HsSuggestionService


def get_hs_suggestion_service(
    ctx: TenantContext = Depends(get_tenant_context),
    sessions: SessionMaker = Depends(get_session_factory),
    router: ModelRouter = Depends(get_ai_router),
) -> HsSuggestionService:
    """Opens its own short transactions: none is held across the model call."""
    return HsSuggestionService(ctx, hs_suggestion_scope(sessions), HsRankReader(router))
