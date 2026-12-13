"""Screening request/response schemas (ADRs 0234, 0235; screens PTY-10, SCR-01)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.core.screening_constants import (
    AUTHORISATION_REFERENCE_MAX,
    DECISION_REASON_MIN,
    ListEntityType,
    ListNameKind,
    ListVersionStatus,
    MatchDecision,
    MatchStatus,
    MatchType,
    ScreeningListCode,
    ScreeningStatus,
    ScreeningTrigger,
)
from app.schemas.common import StrictModel


class ListVersionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    list_code: ScreeningListCode
    version_label: str
    published_at: datetime | None
    fetched_at: datetime
    last_checked_at: datetime
    entry_count: int
    name_count: int
    status: ListVersionStatus


class ScreeningListRead(BaseModel):
    """One official list: where it comes from, its licence, and the version screened against."""

    list_code: ScreeningListCode
    name: str
    publisher: str
    source_url: str
    licence: str
    licence_verified: bool
    # Refreshed by this deployment (`SCREENING_LISTS`).
    enabled: bool
    current: ListVersionRead | None


class ScreeningListsRead(BaseModel):
    lists: list[ScreeningListRead]
    # Shown with every result: the publishers' files are authoritative.
    notice: str


class ScreenedList(BaseModel):
    """A list and the version a screening used."""

    list_code: ScreeningListCode
    list_name: str
    version_id: uuid.UUID
    version_label: str
    published_at: datetime | None = None


class ScreeningMatchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    screening_id: uuid.UUID
    party_id: uuid.UUID
    list_code: ScreeningListCode
    list_name: str = ""
    list_version_id: uuid.UUID
    version_label: str
    entry_ref: str
    entity_type: ListEntityType
    listed_name: str
    matched_name: str
    matched_name_kind: ListNameKind
    screened_name: str
    sub_list: str | None
    programmes: list[str]
    countries: list[str]
    listed_on: date | None
    score: Decimal
    match_type: MatchType
    status: MatchStatus
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    decision_reason: str | None
    authorisation_reference: str | None
    carried_from_id: uuid.UUID | None
    version: int


class ScreeningRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    party_id: uuid.UUID
    trigger: ScreeningTrigger
    context_type: str | None
    context_id: uuid.UUID | None
    screened_names: list[str]
    screened_country: str | None
    lists: list[ScreenedList]
    # Relative to current configuration. A clear result only applies to the versions used.
    missing_list_codes: list[ScreeningListCode] = Field(default_factory=list)
    status: ScreeningStatus
    match_count: int
    pending_count: int
    confirmed_count: int
    is_latest: bool
    screened_at: datetime
    screened_by: uuid.UUID | None


class ScreeningDetail(ScreeningRead):
    matches: list[ScreeningMatchRead]


class MatchDecisionRequest(StrictModel):
    """`cleared`: not the listed party (releases the hold). `confirmed`: it is the listed party
    (the hold stays). `authorised`: it is, but this trade is permitted — owners only, with the
    licence or legal basis in `authorisation_reference` (releases the hold). Nothing is cancelled
    or reported automatically (ADR 0234 §6)."""

    decision: MatchDecision
    reason: Annotated[str, Field(min_length=DECISION_REASON_MIN, max_length=2000)]
    authorisation_reference: Annotated[
        str | None, Field(max_length=AUTHORISATION_REFERENCE_MAX)
    ] = None


class HeldParty(BaseModel):
    """A party holding a record, in a 409 `screening_unresolved` problem's details: its latest
    screening and the matches that hold (undecided, and confirmed without an authorisation)."""

    party_id: uuid.UUID
    name: str
    screening_id: uuid.UUID
    pending_matches: int
    confirmed_matches: int
    match_ids: list[uuid.UUID]
    pending_match_ids: list[uuid.UUID]
    confirmed_match_ids: list[uuid.UUID]


class NameHit(BaseModel):
    """One listed entry a name matched (sign-up screening and previews; nothing stored)."""

    screened_name: str
    list_code: ScreeningListCode
    version_id: uuid.UUID
    version_label: str
    entry_ref: str
    entity_type: ListEntityType
    listed_name: str
    matched_name: str
    matched_name_kind: ListNameKind
    sub_list: str | None
    programmes: list[str]
    countries: list[str]
    listed_on: date | None
    score: Decimal
    match_type: MatchType
    entry_fingerprint: str


class NameScreeningResult(BaseModel):
    lists: list[ScreenedList]
    hits: list[NameHit]

    @property
    def screened(self) -> bool:
        """False when no list is loaded: nothing was checked, which is not the same as clear."""
        return bool(self.lists)
