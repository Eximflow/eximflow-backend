from __future__ import annotations

from app.services.hs_decision_service import HsDecisionService


def get_hs_decision_service() -> HsDecisionService:
    return HsDecisionService()
