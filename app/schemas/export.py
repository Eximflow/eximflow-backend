"""List and report exports (IMX-01, IMX-03, RPT-02; ADR 0076, 0111)."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from app.core.record_constants import ExportFormat, ExportResource, ExportStatus
from app.core.report_constants import ReportKey
from app.schemas.common import CountryCode, StrictModel

ColumnKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
GroupKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
SortKey = Annotated[str, StringConstraints(pattern=r"^-?[a-z][a-z0-9_]{0,38}$")]


class PartyClause(StrictModel):
    field: str
    op: str
    values: Annotated[
        list[Annotated[str, StringConstraints(max_length=300)]], Field(max_length=300)
    ]

    @model_validator(mode="after")
    def validate_clause(self) -> PartyClause:
        numeric = self.field in {"terms", "registrations"}
        if numeric:
            ops = {"eq", "gt", "gte", "lt", "lte", "between"}
        elif self.field == "name":
            ops = {"eq", "neq", "contains"}
        elif self.field in {"status", "currency", "role", "country", "incoterm", "channel"}:
            ops = {"in", "not_in"}
        else:
            raise ValueError("Unknown party field")
        if self.op in {"empty", "not_empty"} and not self.values:
            return self
        if self.op not in ops or not self.values or not all(self.values):
            raise ValueError("Invalid party filter")
        if self.op not in {"in", "not_in"} and len(self.values) != (
            2 if self.op == "between" else 1
        ):
            raise ValueError("Invalid filter value count")
        if numeric and any(
            not re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,20})?", v) for v in self.values
        ):
            raise ValueError("Invalid party filter number")
        if self.field == "status" and set(self.values) - {"active", "inactive", "archived"}:
            raise ValueError("Unsupported party status")
        return self


class ExportFilters(StrictModel):
    """The list's current filter. Each resource accepts the filters its list screen has."""

    q: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    status: Annotated[
        list[Annotated[str, StringConstraints(max_length=32)]], Field(max_length=20)
    ] = Field(default_factory=list)
    customer_id: uuid.UUID | None = None
    role: Annotated[str, StringConstraints(max_length=32)] | None = None
    party_clauses: Annotated[list[PartyClause], Field(max_length=60)] = Field(default_factory=list)
    party_ids: Annotated[list[uuid.UUID], Field(min_length=1)] = Field(default_factory=list)
    roles_any: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=32)]], Field(max_length=32)
    ] = Field(default_factory=list)
    registrations: Annotated[int, Field(ge=0)] | None = None
    destination_country: list[CountryCode] = Field(default_factory=list)
    etd_from: date | None = None
    etd_to: date | None = None
    country: CountryCode | None = None
    category: Annotated[str, StringConstraints(max_length=16)] | None = None
    hs_chapter: Annotated[str, StringConstraints(pattern=r"^[0-9]{2}$")] | None = None
    hs_chapter_empty: bool | None = None
    is_dg: bool | None = None
    trade_direction: Annotated[str, StringConstraints(max_length=8)] | None = None
    created_from: AwareDatetime | None = None
    created_to: AwareDatetime | None = None
    include_archived: bool = False
    include_inactive: bool = False


class ExportCreate(StrictModel):
    """A list (`resource`) or a report (`report`, with its `group_by` and `sort`). A list's
    filters are its screen's (`ExportFilters`); a report's are its catalogue filters."""

    resource: ExportResource | None = None
    report: ReportKey | None = None
    format: ExportFormat = ExportFormat.CSV
    filters: dict[str, JsonValue] = Field(default_factory=dict)
    # Column keys in the order wanted; omitted: the list's default columns (every column of a
    # report the requester may see).
    columns: Annotated[list[ColumnKey], Field(min_length=1, max_length=60)] | None = None
    group_by: GroupKey | None = None
    sort: SortKey | None = None

    @model_validator(mode="after")
    def _one_source(self) -> ExportCreate:
        if self.report is not None:
            if self.resource not in (None, ExportResource.REPORT):
                raise ValueError("Give either a list (resource) or a report, not both.")
            self.resource = ExportResource.REPORT
            return self
        if self.resource is None or self.resource is ExportResource.REPORT:
            raise ValueError("Name the list (resource) or the report to export.")
        if self.format is ExportFormat.PDF:
            raise ValueError("PDF is available for reports; export lists as CSV or XLSX.")
        if self.group_by is not None or self.sort is not None:
            raise ValueError("group_by and sort apply to reports.")
        ExportFilters.model_validate(self.filters)
        return self

    def list_filters(self) -> ExportFilters:
        return ExportFilters.model_validate(self.filters)


class ExportRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    resource: ExportResource
    resource_label: str = ""
    report: ReportKey | None = None
    group_by: str | None = None
    sort: str | None = None
    format: ExportFormat
    filters: dict[str, object]
    columns: list[str]
    status: ExportStatus
    row_count: int | None
    size_bytes: int | None
    file_name: str | None
    error: str | None
    created_at: datetime
    created_by: uuid.UUID | None
    started_at: datetime | None
    finished_at: datetime | None
    expires_at: datetime | None
    # Only on GET /exports/{id} of a ready export: a short-lived signed link.
    download_url: str | None = None
    download_expires_at: datetime | None = None


class ExportColumnRead(BaseModel):
    key: str
    label: str
    default: bool


class ExportResourceRead(BaseModel):
    resource: ExportResource
    label: str
    columns: list[ExportColumnRead]
    filters: list[str]
