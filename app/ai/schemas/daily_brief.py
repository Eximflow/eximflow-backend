"""Typed output of `brief_wording` (#130): the daily brief's facts, re-worded.

The model never supplies a fact: it words each fact code built (by `fact_id`). Code checks that
every fact is worded once and that every number in a line is a number of its own fact; anything
else and the template brief goes instead.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DailyBriefLine(_Strict):
    # Plain `str`: `narrow_choices` swaps in the offered fact ids.
    fact_id: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class DailyBriefWording(_Strict):
    lines: list[DailyBriefLine] = Field(max_length=6)
