from __future__ import annotations

from app.services.hs_suggestion_service import HsSuggestionService


def get_hs_suggestion_service() -> HsSuggestionService:
    return HsSuggestionService()
