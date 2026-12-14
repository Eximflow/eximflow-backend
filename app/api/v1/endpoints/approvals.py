"""Approvals queue and decisions (BUILD_PROMPT §5, §10). Thin: validate, call the service."""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import get_approval_service, require
from app.api.screens import screens
from app.core.approval_constants import ApprovalStatus, ApprovalTab, AutomationKey
from app.core.http import etag_for
from app.core.permissions import Permission
from app.schemas.approval import ApprovalPage, ApprovalRead, ApproveRequest, RejectRequest
from app.schemas.auth import CurrentUser
from app.services.approval_service import ApprovalService

# The deciding member (role + approval limit) is needed by the service, not just checked.
DECIDE = require(Permission.APPROVALS_DECIDE)

router = APIRouter(prefix="/approvals", tags=["approvals"])

READ = [Depends(require(Permission.TRADE_READ))]


@router.get(
    "",
    response_model=ApprovalPage,
    dependencies=READ,
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def list_approvals(
    status: ApprovalStatus | Literal["all"] = ApprovalStatus.PENDING,
    automation: AutomationKey | None = None,
    tab: ApprovalTab = ApprovalTab.ALL,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: ApprovalService = Depends(get_approval_service),
) -> ApprovalPage:
    return await service.list(
        status=None if status == "all" else ApprovalStatus(status),
        automation=automation,
        tab=tab,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/{approval_id}",
    response_model=ApprovalRead,
    dependencies=READ,
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def get_approval(
    approval_id: uuid.UUID,
    response: Response,
    service: ApprovalService = Depends(get_approval_service),
) -> ApprovalRead:
    approval = await service.get(approval_id)
    response.headers["ETag"] = etag_for(approval.version)
    return approval


@router.post(
    "/{approval_id}/approve",
    response_model=ApprovalRead,
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def approve(
    approval_id: uuid.UUID,
    body: ApproveRequest,
    response: Response,
    actor: CurrentUser = Depends(DECIDE),
    service: ApprovalService = Depends(get_approval_service),
) -> ApprovalRead:
    approval = await service.approve(approval_id, body, actor)
    response.headers["ETag"] = etag_for(approval.version)
    return approval


@router.post(
    "/{approval_id}/reject",
    response_model=ApprovalRead,
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def reject(
    approval_id: uuid.UUID,
    body: RejectRequest,
    response: Response,
    actor: CurrentUser = Depends(DECIDE),
    service: ApprovalService = Depends(get_approval_service),
) -> ApprovalRead:
    approval = await service.reject(approval_id, body, actor)
    response.headers["ETag"] = etag_for(approval.version)
    return approval


# --- #125 phone approvals (ADR 0210 §7): step-up links and deciding through one.
from app.api.deps.phone_approvals import (  # noqa: E402
    get_second_factor_age,
    get_step_up_service,
)
from app.core.problem_codes import problems  # noqa: E402
from app.core.problem_codes.phone_approvals import NOT_PHONE_ELIGIBLE  # noqa: E402
from app.schemas.phone_approval import StepUpDecision, StepUpLink  # noqa: E402
from app.services.phone_approval_service import StepUpService  # noqa: E402


@router.post(
    "/{approval_id}/step-up",
    response_model=StepUpLink,
    operation_id="start_approval_step_up",
    summary="A short-lived link to decide this approval after re-verifying identity",
    openapi_extra={**screens("AI-02", "AI-15"), **problems(NOT_PHONE_ELIGIBLE)},
)
async def start_approval_step_up(
    approval_id: uuid.UUID,
    actor: CurrentUser = Depends(DECIDE),
    service: StepUpService = Depends(get_step_up_service),
) -> StepUpLink:
    """A one-time link (15 minutes) for this member; 409 `not_phone_eligible` for approvals that
    are never decided from the phone (bank details, payments, filings, deletion)."""
    return await service.start(approval_id, actor)


@router.post(
    "/{approval_id}/step-up/decide",
    response_model=ApprovalRead,
    operation_id="decide_approval_step_up",
    summary="Approve or reject through a step-up link (second factor re-verified recently)",
    openapi_extra=screens("AI-02", "AI-15"),
)
async def decide_approval_step_up(
    approval_id: uuid.UUID,
    body: StepUpDecision,
    response: Response,
    actor: CurrentUser = Depends(DECIDE),
    age: int | None = Depends(get_second_factor_age),
    service: StepUpService = Depends(get_step_up_service),
) -> ApprovalRead:
    """403 `phone_step_up_required` until the session's second factor is re-verified; 409
    `phone_token_invalid` for an unknown, expired, used or someone else's link. Then the normal
    approve or reject."""
    approval = await service.decide(approval_id, body, actor, second_factor_age_minutes=age)
    response.headers["ETag"] = etag_for(approval.version)
    return approval


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 470
