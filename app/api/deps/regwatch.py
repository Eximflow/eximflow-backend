"""Providers for regulatory watch (`/ops/v1/reg-sources`, #169)."""

from __future__ import annotations

from fastapi import Depends

from app.api.deps import get_session_factory
from app.api.ops.deps import get_operator
from app.db.session import SessionMaker
from app.schemas.platform_ops import Operator
from app.services.regwatch.sources import RegSourceService


def get_reg_source_service(
    operator: Operator = Depends(get_operator),
    sessions: SessionMaker = Depends(get_session_factory),
) -> RegSourceService:
    return RegSourceService(sessions, operator)
