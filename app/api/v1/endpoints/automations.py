"""Automations: stats and approval level per automation (BUILD_PROMPT §1.4, §10)."""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, Depends, Header

from app.api.deps import get_automation_readiness_service, get_automation_service, require
from app.api.screens import screens
from app.core.approval_constants import AutomationKey
from app.core.http import parse_if_match
from app.core.permissions import Permission
from app.schemas.automation import (
    AutomationRead,
    AutomationReadinessRead,
    AutonomySuggestionRead,
    PolicyRead,
    PolicyWrite,
)
from app.services.automation_readiness_service import AutomationReadinessService
from app.services.automation_service import AutomationService

router = APIRouter(prefix="/automations", tags=["automations"])


@router.get(
    "",
    response_model=list[AutomationRead],
    dependencies=[Depends(require(Permission.TRADE_READ))],
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def list_automations(
    service: AutomationService = Depends(get_automation_service),
) -> list[AutomationRead]:
    return await service.list()


@router.get(
    "/suggestions",
    response_model=list[AutonomySuggestionRead],
    dependencies=[Depends(require(Permission.TRADE_READ))],
)
async def list_autonomy_suggestions(
    service: AutomationService = Depends(get_automation_service),
) -> list[AutonomySuggestionRead]:
    """Earned autonomy: suggested level changes. Suggestions only; nothing is raised on its own."""
    return await service.suggestions()


@router.get(
    "/{key}/readiness",
    response_model=AutomationReadinessRead,
    summary="Readiness of an automation's actions to run on their own",
    dependencies=[Depends(require(Permission.TRADE_READ))],
    openapi_extra=screens("AI-06"),
)
async def get_automation_readiness(
    key: str,
    service: AutomationReadinessService = Depends(get_automation_readiness_service),
) -> AutomationReadinessRead:
    """Per action and recipient class: the level, the autonomy gate and this workspace's
    evidence for it (last 90 days), rates with intervals and recent examples (ADR 0210 §5.4).
    404 for an unknown automation. Reads only; no AI is called."""
    return await service.readiness(key)


@router.put(
    "/{key}/policy",
    response_model=PolicyRead,
    dependencies=[Depends(require(Permission.AUTOMATIONS_MANAGE))],
    openapi_extra=screens("AI-02", "AI-03", "AI-04", "AI-05", "AI-06"),
)
async def put_policy(
    key: AutomationKey,
    body: PolicyWrite,
    if_match: str | None = Header(default=None),
    service: AutomationService = Depends(get_automation_service),
) -> PolicyRead:
    """Set an automation's level for one action and recipient class. Raising it above "always
    ask" needs the autonomy gate met on this workspace's evidence: 409 `autonomy_gate_not_met`
    names what is missing (ADR 0213). Lowering always works."""
    expected = parse_if_match(if_match) if if_match is not None else None
    return await service.put_policy(key, body, expected_version=expected)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 480
