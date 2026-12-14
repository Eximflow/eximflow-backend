"""Approvals from the phone (#125, ADR 0210 §7): step-up links and deciding through one."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

from app.core.approval_constants import RejectReasonCode
from app.schemas.common import StrictModel


class StepUpLink(BaseModel):
    """A short-lived web link to decide one approval after re-verifying identity."""

    url: str
    expires_at: datetime


class StepUpDecision(StrictModel):
    """Decide through a step-up link: the link's one-time token, and approve or reject."""

    token: Annotated[
        str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    ]
    action: Literal["approve", "reject"]
    # Required to reject (as on the web), ignored to approve.
    reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
        | None
    ) = None
    reason_code: RejectReasonCode | None = None
