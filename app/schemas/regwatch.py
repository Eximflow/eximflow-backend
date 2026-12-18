"""Regulatory watch (`/ops/v1/reg-sources`, `/ops/v1/reg-changes`; #169, ADR 0269)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.copy.regwatch import REG_SOURCES
from app.core.platform_ops_constants import RegSourceKind, RegSourceStatus

INTERVAL_MIN, INTERVAL_MAX = 1, 720


def schedule_text(hours: int) -> str:
    """The display schedule of a fetch interval ("Daily", "Every 6 hours")."""
    if hours == 1:
        return REG_SOURCES["schedule_hourly"]
    if hours == 24:
        return REG_SOURCES["schedule_daily"]
    if hours % 24 == 0:
        return REG_SOURCES["schedule_days"].format(days=hours // 24)
    return REG_SOURCES["schedule_hours"].format(hours=hours)


def _pack(value: str) -> str:
    return value.strip().upper()


class RegSourceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pack: str = Field(min_length=2, max_length=8, examples=["IN"], description="Pack code.")
    regulator: str = Field(min_length=1, max_length=200, examples=["Synthetic Central Bank"])
    url: str = Field(min_length=1, max_length=2048, examples=["https://regulator.example/notices"])
    kind: RegSourceKind
    fetch_interval_hours: int = Field(default=24, ge=INTERVAL_MIN, le=INTERVAL_MAX)
    active: bool = True

    @field_validator("pack")
    @classmethod
    def _norm_pack(cls, value: str) -> str:
        return _pack(value)

    @field_validator("regulator", "url")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class RegSourceUpdate(BaseModel):
    """Fields to change; at least one."""

    model_config = ConfigDict(extra="forbid")

    pack: str | None = Field(default=None, min_length=2, max_length=8)
    regulator: str | None = Field(default=None, min_length=1, max_length=200)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    kind: RegSourceKind | None = None
    fetch_interval_hours: int | None = Field(default=None, ge=INTERVAL_MIN, le=INTERVAL_MAX)
    active: bool | None = None

    @field_validator("pack")
    @classmethod
    def _norm_pack(cls, value: str | None) -> str | None:
        return None if value is None else _pack(value)

    @field_validator("regulator", "url")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return None if value is None else value.strip()


class RegSourceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version: int
    pack: str
    regulator: str
    url: str
    kind: RegSourceKind
    fetch_interval_hours: int
    schedule: str = Field(examples=["Daily"], description="The fetch interval, for display.")
    status: RegSourceStatus
    robots_ok: bool | None
    last_checked_at: datetime | None
    last_change_at: datetime | None
    active: bool
    created_at: datetime
    updated_at: datetime


class RegChangeRead(BaseModel):
    """A "source changed" item: a fetched copy of a page that differs from the one before it.
    Raised whether or not AI is on; with AI on, proposals may follow."""

    snapshot_id: uuid.UUID
    source_id: uuid.UUID
    pack: str
    regulator: str
    url: str
    fetched_at: datetime
    content_hash: str = Field(description="SHA-256 of the fetched bytes.")
    content_type: str
    size_bytes: int
    previous_snapshot_id: uuid.UUID | None
    proposal_count: int = Field(ge=0)
    reconciliation_stage: str | None = Field(
        default=None,
        description="Parked AI stage requiring provider history review before resubmission.",
    )
