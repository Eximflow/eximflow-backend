"""Typed output of `hs_rank` (ADR 0084 amendment 2): a choice among tariff lines we retrieved.

There is no field for a code: the model names candidate ids. Ids are plain strings here because an
unknown one drops that option in code, it does not fail the whole answer.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Ref = Annotated[str, StringConstraints(min_length=1, max_length=40)]
Sentence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Choice = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HsRankedOption(_Strict):
    candidate_id: Ref
    why: Sentence
    supporting: list[Ref] = Field(max_length=20, description="Ids of facts for this line.")
    opposing: list[Ref] = Field(max_length=20, description="Ids of facts against it.")
    unresolved: list[Sentence] = Field(max_length=5, description="What is still not stated.")
    confidence: Annotated[float, Field(ge=0, le=1)]


class HsRankChoice(_Strict):
    text: Choice
    candidate_ids: list[Ref] = Field(max_length=20)


class HsRankQuestion(_Strict):
    fact: Ref = Field(description="Short snake_case name of the missing fact.")
    text: Sentence
    choices: list[HsRankChoice] = Field(max_length=8)


class HsRanking(_Strict):
    options: list[HsRankedOption] = Field(max_length=3)
    question: HsRankQuestion | None = None
