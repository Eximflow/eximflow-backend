"""Regulatory watch outputs (#169, ADR 0269): `reg_relevance.v1` and `pack_change_proposal.v1`.

Both are read from a regulator's page change (untrusted web content, tool-less readers). Targets
must be datum paths from the candidate list code built from the pack; quotes are checked verbatim
against the stored snapshot by `app.services.regwatch.extract`, never trusted."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

MAX_TARGETS = 10
MAX_CHANGES = 10


class RegRelevance(BaseModel):
    """Does the change touch any of the pack data listed?"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    relevant: bool
    targets: list[str] = Field(
        default_factory=list,
        max_length=MAX_TARGETS,
        description="Datum paths from the candidate list that the change may affect.",
    )
    reason: str = Field(default="", max_length=500)
    confidence: float = Field(ge=0, le=1)


class ProposedPackChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    target_key: str = Field(min_length=1, max_length=200, description="A candidate datum path.")
    proposed_value: str = Field(min_length=1, max_length=500)
    effective_from: date
    effective_to: date | None = None
    summary: str = Field(min_length=1, max_length=1000)
    quote: str = Field(
        min_length=1, max_length=1000, description="The words, copied exactly from the page."
    )
    locator: str | None = Field(default=None, max_length=200)
    confidence: float = Field(ge=0, le=1)


class PackChangeExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    changes: list[ProposedPackChange] = Field(default_factory=list, max_length=MAX_CHANGES)
