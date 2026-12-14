"""#125 approvals from the phone: the step-up service and the session's second-factor age."""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.base import (
    DB,
    get_approval_service,
    get_auth,
    get_session_factory,
    get_tenant_context,
)
from app.clients.auth.base import AuthProvider
from app.core.config import get_settings
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker
from app.repositories.approval import ApprovalRepositories
from app.services.api_key_auth import is_api_key
from app.services.approval_service import ApprovalService
from app.services.phone_approval_service import StepUpService


def get_step_up_service(
    db: AsyncSession = DB,
    ctx: TenantContext = Depends(get_tenant_context),
    approvals: ApprovalService = Depends(get_approval_service),
    sessions: SessionMaker = Depends(get_session_factory),
) -> StepUpService:
    return StepUpService(
        ctx, ApprovalRepositories.on(db), approvals, sessions=sessions, settings=get_settings()
    )


async def get_second_factor_age(
    request: Request, auth: AuthProvider = Depends(get_auth)
) -> int | None:
    """Minutes since the session's second factor was verified (Clerk `fva`, through the auth
    port), or None: no second factor, or a workspace API key (never a step-up)."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or is_api_key(token):
        return None
    principal = await auth.verify(token)
    if not principal.second_factor_verified:
        return None
    return principal.second_factor_age_minutes
