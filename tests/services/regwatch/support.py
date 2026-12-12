"""Shared by the regulatory-watch tests (#169): a synthetic notice changing India's export
proceeds realisation period, scripted model readings, and a router on the real `tasks.yaml`
with fake providers under each provider name."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.ai.prompts.registry import get_prompt_registry
from app.ai.router.budget import BudgetGuard
from app.ai.router.config import get_router_config
from app.ai.router.recording import AIRunRecorder, InMemoryRecorder
from app.ai.router.router import ModelRouter
from app.clients.budget.fake import MemoryBudgetStore
from app.clients.llm.fake import FakeLLMProvider

URL = "https://regulator.example/notices/realisation"
REGULATOR = "Synthetic Central Bank"
TARGET = "IN.realisation.period_months"
QUOTE = (
    "the period for realisation of export proceeds shall be twelve months from the date of "
    "shipment, with effect from April 1, 2027"
)
BEFORE = b"""<html><body><h1>Notices</h1>
<p>Notice 41: export proceeds shall be realised within nine months.</p>
</body></html>"""
AFTER = (
    b"<html><body><h1>Notices</h1>\n"
    b"<p>Notice 41: export proceeds shall be realised within nine months.</p>\n"
    b"<p>Notice 57 (Synthetic): In partial modification of Notice 41, "
    + QUOTE.encode()
    + b".</p>\n</body></html>"
)


def relevance(relevant: bool = True, targets: list[str] | None = None) -> dict[str, Any]:
    return {
        "relevant": relevant,
        "targets": [TARGET] if targets is None else targets,
        "reason": "The notice changes the realisation period.",
        "confidence": 0.9,
    }


def change(
    value: str = "12",
    *,
    quote: str = QUOTE,
    effective_from: date = date(2027, 4, 1),
    target: str = TARGET,
) -> dict[str, Any]:
    return {
        "target_key": target,
        "proposed_value": value,
        "effective_from": effective_from.isoformat(),
        "effective_to": None,
        "summary": "Exporters get twelve months instead of nine to realise proceeds.",
        "quote": quote,
        "locator": "Notice 57",
        "confidence": 0.9,
    }


def extraction(*changes: dict[str, Any]) -> dict[str, Any]:
    return {"changes": list(changes)}


@dataclass
class Models:
    router: ModelRouter
    anthropic: FakeLLMProvider
    openai: FakeLLMProvider
    recorder: AIRunRecorder

    def calls(self) -> int:
        return len(self.anthropic.calls) + len(self.openai.calls)


def models(recorder: AIRunRecorder | None = None) -> Models:
    anthropic = FakeLLMProvider(provider_name="anthropic")
    openai = FakeLLMProvider(provider_name="openai")
    rec = recorder or InMemoryRecorder()
    router = ModelRouter(
        get_router_config(),
        {"anthropic": anthropic, "openai": openai},
        prompts=get_prompt_registry(),
        recorder=rec,
        budget=BudgetGuard(
            MemoryBudgetStore(), daily_budget_usd=Decimal(100), requests_per_minute=10_000
        ),
    )
    return Models(router, anthropic, openai, rec)
