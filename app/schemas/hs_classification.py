"""HS classification: ask for options, answer a question, decide (ADR 0084 amendment 2)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.common import StrictModel
from app.schemas.product_catalog import ClassificationRead, TariffCodeIn
from app.schemas.tariff_lookup import DatedTariffLineRead

CountryIn = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
RunState = Literal["options", "question", "unresolved"]
UnresolvedReason = Literal[
    "no_product_facts",  # the product states nothing to classify by
    "country_not_loaded",  # no tariff line in force for the country on the date
    "no_suitable_line",  # lines were searched, none fits
    "suggestion_unavailable",  # the AI provider failed or is over budget
]
Outcome = Literal["approved", "corrected", "rejected"]
ReviewReason = Literal["facts_changed", "line_not_in_force"]


class HsAnswer(StrictModel):
    """The answer to a question; `value` null means "I don't know"."""

    fact: Annotated[str, StringConstraints(pattern=r"^[a-z_]{2,40}$")]
    value: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ] | (None)


class HsRunCreate(StrictModel):
    country: CountryIn
    on: date | None = Field(default=None, description="Classification date; today when left out.")
    answers: list[HsAnswer] = Field(default_factory=list, max_length=10)


class HsFactRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(description="Stable within the run, e.g. `f1`; options cite it.")
    fact: str = Field(description="Product field, or the fact a question asked for.")
    value: str | None = Field(description='Null when the person answered "I don\'t know".')
    source: Literal["product", "answer"]


class HsOptionRead(BaseModel):
    line: DatedTariffLineRead
    why: str
    supporting: list[str] = Field(description="Ids of the facts for this line.")
    opposing: list[str] = Field(description="Ids of the facts against it.")
    unresolved: list[str] = Field(description="What is still not stated, in plain words.")
    confidence: float = Field(ge=0, le=1)


class HsQuestionRead(BaseModel):
    fact: str
    text: str
    choices: list[str] = Field(description="Each separates at least two remaining lines.")


class HsRunRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    country: str
    classified_on: date
    state: RunState
    reason: UnresolvedReason | None
    message: str | None = Field(description="Plain words for `reason`, and the manual way.")
    facts: list[HsFactRead]
    options: list[HsOptionRead] = Field(max_length=3)
    question: HsQuestionRead | None
    created_at: datetime


class HsDecisionCreate(StrictModel):
    country: CountryIn
    outcome: Outcome
    run_id: uuid.UUID | None = Field(
        default=None, description="Required to approve or reject; optional when correcting."
    )
    on: date | None = Field(default=None, description="Classification date; today when left out.")
    code: TariffCodeIn | None = None
    reason: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ] = None

    @model_validator(mode="after")
    def _shape(self) -> HsDecisionCreate:
        if (self.outcome == "rejected") != (self.code is None):
            raise ValueError("Give a code to approve or correct, and none to reject.")
        if self.outcome != "approved" and self.reason is None:
            raise ValueError("Say why when you correct or reject.")
        if self.outcome != "corrected" and self.run_id is None:
            raise ValueError("Say which suggestion you are approving or rejecting.")
        return self


class HsDecisionRead(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID | None
    country: str
    classified_on: date
    outcome: Outcome
    code: str | None
    formatted: str | None
    previous_code: str | None
    reason: str | None
    description: str | None = Field(description="Of the tariff line when it was decided.")
    edition: str | None
    decided_by: uuid.UUID | None
    decided_at: datetime


class HsClassificationOverview(BaseModel):
    """The review panel: the saved code, the latest suggestion and every decision."""

    country: str
    classification: ClassificationRead | None
    latest_run: HsRunRead | None
    decisions: list[HsDecisionRead] = Field(description="Newest first, at most 50.")
    review_reasons: list[ReviewReason] = Field(
        description="Why the saved decision needs another look; empty when it does not."
    )


class HsDecisionResult(BaseModel):
    decision: HsDecisionRead
    classification: ClassificationRead | None
