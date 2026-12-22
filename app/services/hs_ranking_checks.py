"""What of a model's ranking may be shown (ADR 0084 amendment 2). Pure.

The model chose by candidate id; everything about a line comes from our record of it. An option or
question that names something we did not send, or writes out a tariff code that is not a
candidate's, is dropped rather than repaired.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence

from app.ai.schemas.hs_ranking import HsRankedOption, HsRanking, HsRankQuestion
from app.rules.hs_candidates import TariffCandidate
from app.schemas.hs_classification import HsFactRead, HsOptionRead, HsQuestionRead
from app.schemas.tariff_lookup import DatedTariffLineRead
from app.services.ai_draft_service import HS_MAX_CONFIDENCE
from app.validators.hs import format_hs_code

# Six digits or more, plain or grouped as 0306.17.20 or 0306 17 20.
_CODE = re.compile(r"(?<!\d)\d{4}[ .]?\d{2}(?:[ .]?\d{2}){0,3}(?!\d)")
_FACT_NAME = re.compile(r"[a-z_]{2,40}")  # as `HsAnswer.fact`, so the answer can be sent back


def checked(
    ranking: HsRanking,
    candidates: Mapping[str, TariffCandidate],
    facts: Sequence[HsFactRead],
) -> tuple[list[HsOptionRead], HsQuestionRead | None]:
    codes = [c.code for c in candidates.values()]
    # "I don't know" is no evidence for or against a line.
    stated = {f.id for f in facts if f.value is not None}
    options: list[HsOptionRead] = []
    for ranked in ranking.options:
        option = _option(ranked, candidates, stated, codes)
        if option is not None and all(o.line.code != option.line.code for o in options):
            options.append(option)
    # Models don't reliably put the best first; equal ones keep the model's order.
    options.sort(key=lambda o: -o.confidence)
    answered = {f.fact for f in facts if f.source == "answer"}
    return options, _question(ranking.question, candidates, answered, codes)


def _option(
    ranked: HsRankedOption,
    candidates: Mapping[str, TariffCandidate],
    stated: Collection[str],
    codes: Sequence[str],
) -> HsOptionRead | None:
    line = candidates.get(ranked.candidate_id)
    supporting = _known(ranked.supporting, stated)
    if line is None or not supporting or _foreign_code(ranked.why, codes):
        return None
    return HsOptionRead(
        line=_line_read(line),
        why=ranked.why,
        supporting=supporting,
        opposing=[f for f in _known(ranked.opposing, stated) if f not in supporting],
        unresolved=[u for u in dict.fromkeys(ranked.unresolved) if not _foreign_code(u, codes)],
        confidence=round(min(ranked.confidence, HS_MAX_CONFIDENCE), 4),
    )


def _question(
    question: HsRankQuestion | None,
    candidates: Mapping[str, TariffCandidate],
    answered: Collection[str],
    codes: Sequence[str],
) -> HsQuestionRead | None:
    if question is None:
        return None
    fact = re.sub(r"[\s-]+", "_", question.fact.strip().lower())
    if not _FACT_NAME.fullmatch(fact) or fact in answered or _foreign_code(question.text, codes):
        return None
    choices: dict[str, frozenset[str]] = {}
    for choice in question.choices:
        left = frozenset(_known(choice.candidate_ids, candidates))
        if left and not _foreign_code(choice.text, codes):
            choices.setdefault(choice.text, left)
    if len(set(choices.values())) < 2:
        return None
    return HsQuestionRead(fact=fact, text=question.text, choices=list(choices))


def _known(ids: Sequence[str], known: Collection[str]) -> list[str]:
    return [i for i in dict.fromkeys(ids) if i in known]


def _foreign_code(text: str, codes: Sequence[str]) -> bool:
    """Does `text` write out a code that is neither a candidate's nor its subheading's?"""
    found = ("".join(ch for ch in m.group() if ch.isdigit()) for m in _CODE.finditer(text))
    return any(not any(code.startswith(digits) for code in codes) for digits in found)


def _line_read(line: TariffCandidate) -> DatedTariffLineRead:
    return DatedTariffLineRead(
        country=line.country,
        code=line.code,
        formatted=format_hs_code(line.code),
        schedule=line.schedule,
        hs6=line.hs6,
        description=line.description,
        unit=line.unit,
        edition=line.edition,
        valid_from=line.valid_from,
        valid_to=line.valid_to,
    )
