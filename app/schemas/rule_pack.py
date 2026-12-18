"""Rule packs, required-documents preview and rule suggestions."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.core.rules_constants import (
    RuleOrigin,
    RulePackStatus,
    RulePackVersionStatus,
    RuleSuggestionSource,
    RuleSuggestionStatus,
)
from app.rules.regions import is_valid_jurisdiction
from app.rules.requirements import DependencySpec, RequiredDocument, RuleSpec, ShipmentFacts
from app.schemas.common import Decimal4, DecimalIn, Name, StrictModel

PackCode = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,39}$")
]
Notes = Annotated[str, Field(max_length=2000)]
Rules = Annotated[list[RuleSpec], Field(max_length=500)]
Dependencies = Annotated[list[DependencySpec], Field(max_length=500)]


def _jurisdiction(value: str) -> str:
    value = value.strip()
    value = value if value == "_global" else value.upper()
    if not is_valid_jurisdiction(value):
        raise ValueError("Use _global, a two-letter country code or a region such as EU or GCC.")
    return value


class RulePackCreate(StrictModel):
    code: PackCode
    name: Name
    description: Annotated[str, Field(max_length=2000)] | None = None
    jurisdiction: str
    rules: Rules = Field(default_factory=list)
    dependencies: Dependencies = Field(default_factory=list)
    notes: Notes | None = None

    @field_validator("jurisdiction")
    @classmethod
    def _valid_jurisdiction(cls, v: str) -> str:
        return _jurisdiction(v)


class RulePackUpdate(StrictModel):
    """Replaces the draft's content (rules and dependencies) and the pack's details."""

    name: Name
    description: Annotated[str, Field(max_length=2000)] | None = None
    jurisdiction: str
    rules: Rules
    dependencies: Dependencies = Field(default_factory=list)
    notes: Notes | None = None

    @field_validator("jurisdiction")
    @classmethod
    def _valid_jurisdiction(cls, v: str) -> str:
        return _jurisdiction(v)


class RulePackPublish(StrictModel):
    notes: Notes | None = None


class RulePackVersionRead(BaseModel):
    id: uuid.UUID
    version_no: int
    status: RulePackVersionStatus
    notes: str | None
    published_at: datetime | None
    published_by: uuid.UUID | None
    created_at: datetime
    rules: list[RuleSpec]
    dependencies: list[DependencySpec]


class RulePackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: str | None
    jurisdiction: str
    status: RulePackStatus
    origin: RuleOrigin
    published_version_no: int | None
    version: int
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None


class RulePackDetail(RulePackRead):
    published: RulePackVersionRead | None = None
    draft: RulePackVersionRead | None = None


# ---------------------------------------------------------------- preview


class RequiredDocumentsPreviewRequest(StrictModel):
    facts: ShipmentFacts


class PackUsed(BaseModel):
    code: str
    jurisdiction: str
    version_no: int


class RequiredDocumentsPreview(BaseModel):
    # "starter" until the workspace has rule packs of its own.
    source: Literal["tenant", "starter"]
    packs: list[PackUsed]
    documents: list[RequiredDocument]
    # The day the rules were in force on: the request's date, else today in the workspace's
    # time zone.
    on_date: date | None = None


# ---------------------------------------------------------------- suggestions


class SuggestionEvidence(StrictModel):
    kind: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    ref: Annotated[str, Field(min_length=1, max_length=200)]
    summary: Annotated[str, Field(min_length=1, max_length=1000)]


class RuleSuggestionCreate(StrictModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    rule_pack_id: uuid.UUID | None = None
    proposed_rule: RuleSpec
    evidence: Annotated[list[SuggestionEvidence], Field(min_length=1, max_length=50)]
    source: RuleSuggestionSource = RuleSuggestionSource.MANUAL
    confidence: Annotated[DecimalIn, Field(ge=0, le=1, decimal_places=4)] | None = None


class RuleSuggestionAccept(StrictModel):
    edited_rule: RuleSpec | None = None
    # Required when the suggestion doesn't name a pack.
    rule_pack_id: uuid.UUID | None = None
    note: Notes | None = None


class RuleSuggestionReject(StrictModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RuleSuggestionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    rule_pack_id: uuid.UUID | None
    proposed_rule: RuleSpec
    evidence: list[SuggestionEvidence]
    source: RuleSuggestionSource
    confidence: Decimal4 | None
    status: RuleSuggestionStatus
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    decision_note: str | None
    accepted_version_id: uuid.UUID | None
    version: int
    created_at: datetime
