"""Deadlines calendar (CAL-01): every dated deadline of the workspace in a time range."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class CalendarEventKind(StrEnum):
    CUTOFF = "cutoff"
    ETD = "etd"
    ETA = "eta"
    GUARANTEE_EXPIRY = "guarantee_expiry"
    BANK_MATURITY = "bank_maturity"
    LC_EXPIRY = "lc_expiry"
    LC_PRESENTATION = "lc_presentation"
    REALISATION_DUE = "realisation_due"
    PAYMENT_DUE = "payment_due"
    LICENCE_EXPIRY = "licence_expiry"
    CERTIFICATE_EXPIRY = "certificate_expiry"
    TASK_DUE = "task_due"


# Kinds that show money: only for roles with `finance:read`.
FINANCE_KINDS = frozenset(
    {
        CalendarEventKind.PAYMENT_DUE,
        CalendarEventKind.REALISATION_DUE,
        CalendarEventKind.GUARANTEE_EXPIRY,
        CalendarEventKind.BANK_MATURITY,
    }
)

# The longest range one request may ask for.
MAX_RANGE_DAYS = 93


class CalendarEvent(BaseModel):
    id: str = Field(description='Stable: "<kind>[:<sub>]:<record_id>", e.g. "cutoff:si:<booking>".')
    kind: CalendarEventKind
    label: str = Field(description="Server copy, e.g. 'SI cut-off'.")
    at: datetime
    all_day: bool = Field(description="Date-only deadlines (expiries) have no time of day.")
    time_zone: str | None = Field(
        description="Where the deadline applies: the port of loading's zone for a cut-off."
    )
    subject_type: Literal[
        "shipment",
        "letter_of_credit",
        "bank_guarantee",
        "bank_submission",
        "invoice",
        "realisation",
        "product",
        "party",
        "task",
    ] = Field(description="The record to open.")
    subject_id: uuid.UUID
    ref: str = Field(description="The record's human reference or name.")
    detail: str | None = Field(description="Counterparty or line name shown under the label.")
    done: bool = Field(description="Always false in v1: done items are not listed.")


class CalendarRange(BaseModel):
    items: list[CalendarEvent]
