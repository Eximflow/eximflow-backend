"""Reader: choose among the tariff lines we retrieved for a product (ADR 0084 amendment 2).

The product's facts and the person's answers are one untrusted data block, each with its id. The
candidate lines are trusted reference data and fill the system prompt, each with a short id. The
answer names ids only; `app.services.hs_ranking_checks` checks them against what was sent.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import ClassVar

from app.ai.readers.base import Reader, ReaderInput, UntrustedText
from app.ai.router.router import RouterResult
from app.ai.schemas.hs_ranking import HsRanking
from app.core.tenancy import TenantContext
from app.rules.hs_candidates import TariffCandidate

FACTS_REF = "product_facts"
WORKFLOW = "hs_classification"
UNKNOWN = "I don't know"


def rank_input(
    facts: Sequence[tuple[str, str, str | None]], *, country: str, on: date
) -> ReaderInput:
    """`facts` are `(id, name, value)`; a null value is the answer "I don't know"."""
    text = "\n".join(
        f"{id_} {name}: {UNKNOWN if value is None else ' '.join(value.split())}"
        for id_, name, value in facts
    )
    return ReaderInput(
        items=[UntrustedText(text=text, source="product", ref=FACTS_REF)],
        context={"tariff_country": country, "classified_on": on.isoformat()},
    )


def candidates_text(candidates: Mapping[str, TariffCandidate]) -> str:
    return "\n".join(
        f"{id_} | {c.code} | {c.description} | {c.code[:4]} {c.heading}".rstrip()
        for id_, c in candidates.items()
    )


class HsRankReader(Reader[HsRanking]):
    task: ClassVar[str] = "hs_rank"
    output_type = HsRanking

    async def rank(
        self, ctx: TenantContext, data: ReaderInput, candidates: Mapping[str, TariffCandidate]
    ) -> RouterResult[HsRanking]:
        return await self.read(
            ctx,
            data,
            workflow=WORKFLOW,
            node=self.task,
            prompt_vars={"candidates": candidates_text(candidates)},
        )
