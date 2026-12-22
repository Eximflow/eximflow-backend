"""Suggest tariff lines for a product, or ask one question (PRD-03b; ADR 0084 amendment 2).

Our own data comes first: the lines in force on the date that could fit are looked up without a
model, and a model then only chooses among them. It can't add a code, and nothing on the product
changes: a person decides. No transaction is held across the model call.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final

from app.ai.readers.hs_rank import HsRankReader, rank_input
from app.core import clock, copy
from app.core.exceptions import AIFeatureDisabledError, AppError, NotFoundError
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.models.hs_classification import HsClassificationRun
from app.repositories.hs_classification import HsCandidateRepository, HsSuggestionScope
from app.rules.hs_candidates import (
    TariffCandidate,
    candidate_ids,
    pick_candidates,
    rank_subheadings,
    search_terms,
    sql_pattern,
)
from app.rules.hs_facts import facts_hash, product_facts
from app.schemas.hs_classification import (
    HsFactRead,
    HsOptionRead,
    HsQuestionRead,
    HsRunCreate,
    HsRunRead,
    RunState,
    UnresolvedReason,
)
from app.services.hs_ranking_checks import checked
from app.services.hs_run_read import run_read
from app.services.subject_access import ensure_not_archived

log = get_logger(__name__)

# What names the goods outweighs what describes them; a CAS number is in no tariff description.
_WEIGHTS: Final = {"description": 1, "grade": 1, "cas_number": 0}
_NAME_WEIGHT: Final = 2


@dataclass
class _Outcome:
    reason: UnresolvedReason | None = None
    options: list[HsOptionRead] = field(default_factory=list)
    question: HsQuestionRead | None = None
    ai_run_id: uuid.UUID | None = None

    @property
    def state(self) -> RunState:
        if self.reason is not None:
            return "unresolved"
        return "question" if self.question is not None else "options"


def _facts(product: dict[str, str], data: HsRunCreate) -> list[HsFactRead]:
    # One answer per fact, the last one given.
    answers = {a.fact: a.value for a in data.answers}
    rows = [
        *((name, value, "product") for name, value in product.items()),
        *((name, value, "answer") for name, value in answers.items()),
    ]
    return [
        HsFactRead.model_validate({"id": f"f{n}", "fact": name, "value": value, "source": source})
        for n, (name, value, source) in enumerate(rows, start=1)
    ]


async def _candidates(
    lines: HsCandidateRepository,
    country: str,
    on: date,
    facts: Sequence[HsFactRead],
    held_code: str | None,
) -> list[TariffCandidate]:
    texts = [
        (f.value, _WEIGHTS.get(f.fact, _NAME_WEIGHT) if f.source == "product" else _NAME_WEIGHT)
        for f in facts
        if f.value is not None
    ]
    terms = search_terms([(value, weight) for value, weight in texts if weight])
    pattern = sql_pattern(terms)
    matches = await lines.matching(country, on, pattern) if pattern is not None else []
    ranked = rank_subheadings(matches, terms)
    held = held_code[:6] if held_code and len(held_code) >= 6 else None
    wanted = sorted({*ranked, *([held] if held else [])})
    if not wanted:
        return []
    return pick_candidates(await lines.in_subheadings(country, on, wanted), terms, ranked, held)


class HsSuggestionService:
    def __init__(self, ctx: TenantContext, scope: HsSuggestionScope, reader: HsRankReader) -> None:
        self._ctx = ctx
        self._scope = scope
        self._reader = reader

    async def run(self, product_id: uuid.UUID, data: HsRunCreate) -> HsRunRead:
        on = data.on or clock.now().date()
        candidates: list[TariffCandidate] = []
        reason: UnresolvedReason | None = None
        async with self._scope(self._ctx) as repos:
            product = await repos.products.get(product_id)
            if product is None:
                raise NotFoundError(
                    copy.PRODUCT_CATALOG["product_not_found"],
                    context={"product_id": str(product_id)},
                )
            ensure_not_archived(product.archived_at)
            stated = product_facts(product)
            facts = _facts(stated, data)
            if "name" not in stated and "description" not in stated:
                reason = "no_product_facts"
            elif not await repos.lines.any_in_force(data.country, on):
                reason = "country_not_loaded"
            else:
                candidates = await _candidates(
                    repos.lines, data.country, on, facts, product.hs_code
                )
                if not candidates:
                    reason = "no_suitable_line"
        outcome = (
            _Outcome(reason=reason)
            if reason is not None
            else await self._rank(facts, candidates, data.country, on)
        )
        async with self._scope(self._ctx) as repos:
            run = await repos.runs.add(
                HsClassificationRun(
                    tenant_id=self._ctx.tenant_id,
                    product_id=product_id,
                    country=data.country,
                    classified_on=on,
                    state=outcome.state,
                    reason=outcome.reason,
                    facts_hash=facts_hash(stated),
                    facts=[f.model_dump(mode="json") for f in facts],
                    candidates=[c.code for c in candidates],
                    options=[o.model_dump(mode="json") for o in outcome.options],
                    question=outcome.question.model_dump(mode="json") if outcome.question else None,
                    ai_run_id=outcome.ai_run_id,
                    created_by=self._ctx.actor_id,
                )
            )
            await repos.runs.refresh(run)
            await repos.events.append(
                self._ctx,
                type="product.hs_suggestion_run",
                subject_type="product",
                subject_id=product_id,
                payload={
                    "run_id": str(run.id),
                    "country": run.country,
                    "classified_on": on.isoformat(),
                    "state": run.state,
                    "reason": run.reason,
                    "options": len(outcome.options),
                    "ai_run_id": str(outcome.ai_run_id) if outcome.ai_run_id else None,
                },
            )
            return run_read(run)

    async def _rank(
        self,
        facts: Sequence[HsFactRead],
        candidates: Sequence[TariffCandidate],
        country: str,
        on: date,
    ) -> _Outcome:
        by_id = candidate_ids(candidates)
        try:
            result = await self._reader.rank(
                self._ctx,
                rank_input([(f.id, f.fact, f.value) for f in facts], country=country, on=on),
                by_id,
            )
        except AIFeatureDisabledError:  # switched off since the request was let in: still a 409
            raise
        except AppError:
            log.warning("hs_rank_unavailable")
            return _Outcome(reason="suggestion_unavailable")
        if not result.ok or result.output is None:
            return _Outcome(reason="suggestion_unavailable", ai_run_id=result.run.id)
        options, question = checked(result.output, by_id, facts)
        return _Outcome(
            reason=None if options or question else "no_suitable_line",
            options=options,
            question=question,
            ai_run_id=result.run.id,
        )
