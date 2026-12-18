"""List and report exports (IMX-01, IMX-03, RPT-02; ADR 0076, 0111).

`POST /exports` checks the resource's permission, its columns and filters and the row limit, then
stores a queued job and starts it once the request commits. The job (a Celery task) streams rows
from a server-side cursor in batches into a spooled temporary file (CSV, or XLSX in openpyxl's
write-only mode), uploads it under the tenant's storage prefix, and marks the job ready with a
`export.expire` timer that deletes the file later. `GET /exports/{id}` returns a short-lived
signed link once ready.

Resources are pluggable: `register(ExportSpec(...))` adds one; each names its permission, its
columns (key, label, how to read the cell) and which filters it accepts. A column that shows a
cost, a margin or a supplier names its field class and resource: the caller's field policy decides
whether it is offered and exportable (`field_visible`, ADR 0145); asking for a hidden one is 403
`costs_hidden`. Text cells that a spreadsheet would run as a formula are neutralised.

Reports (`{report, filters, group_by, sort, format}`, ADR 0111) use the same job: the request is
validated by the report service as the requester sees the report (hidden cost or amount columns
can't be asked for), the job walks the report engine with the requester's *current* role (a
column they may no longer see is left out of the file) and writes typed XLSX, CSV or a PDF through
the document engine's renderer; the download link is refused while the export holds a column the
caller may not see.
"""

from __future__ import annotations

import builtins
import csv
import hashlib
import io
import tempfile
import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import IO, Any

from openpyxl import Workbook

from app.clients.pdf.base import PdfRenderer
from app.clients.queue.base import TaskQueue
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.access_policy import AccessPolicy, FieldClass, SensitiveResource, field_visible
from app.core.config import Settings
from app.core.constants import AuditAction, MembershipStatus, TaskQueueName
from app.core.exceptions import NotFoundError, PermissionDeniedError, ValidationFailedError
from app.core.logging import get_logger
from app.core.permissions import Permission
from app.core.record_constants import (
    EXPORT_TASK,
    ExportFormat,
    ExportResource,
    ExportStatus,
    RecordTimer,
)
from app.core.report_constants import REPORT_EXPORT_BATCH, REPORT_PDF_MAX_ROWS, ReportKey
from app.core.reports import CATALOGUE, may_open, report_visibility
from app.core.tenancy import TenantContext
from app.models.export import ExportJob
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.export import ExportQuery, ExportRecord, ExportRepository, ExportUnit
from app.schemas.export import (
    ExportColumnRead,
    ExportCreate,
    ExportFilters,
    ExportRead,
    ExportResourceRead,
)
from app.schemas.pagination import Page
from app.services.auth_service import member_entities, membership_access
from app.services.record_support import ensure_can_see_archived
from app.services.report_service import PreparedReport, ReportService
from app.services.reports.files import ReportFileBuilder, ReportLayout

log = get_logger("exports")

SUBJECT = "export"
STORAGE_PREFIX = "exports/"
_MIME = {
    ExportFormat.CSV: "text/csv",
    ExportFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ExportFormat.PDF: "application/pdf",
}
# A cell starting with one of these is run as a formula by spreadsheet apps (CSV injection).
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

type ExportScope = Callable[[TenantContext], AbstractAsyncContextManager[ExportUnit]]
Cell = str | int | Decimal | date | datetime | None


# ---------------------------------------------------------------- registry


@dataclass(frozen=True)
class Column:
    key: str
    read: Callable[[ExportRecord], object]
    default: bool = True
    # A sensitive column: offered only to callers whose field policy shows this class here.
    field_class: FieldClass | None = None
    resource: SensitiveResource | None = None

    permission: Permission | None = None

    def visible_to(self, policy: AccessPolicy) -> bool:
        if self.permission is not None and self.permission not in policy.permissions:
            return False
        if self.field_class is None or self.resource is None:
            return True
        return field_visible(policy, self.field_class, self.resource)

    @property
    def label(self) -> str:
        return copy.EXPORT_COLUMNS.get(self.key, self.key.replace("_", " ").capitalize())


@dataclass(frozen=True)
class ExportSpec:
    resource: ExportResource
    permission: Permission
    columns: tuple[Column, ...]
    filters: frozenset[str]

    def column(self, key: str) -> Column | None:
        return next((c for c in self.columns if c.key == key), None)

    @property
    def defaults(self) -> list[str]:
        return [c.key for c in self.columns if c.default]


REGISTRY: dict[ExportResource, ExportSpec] = {}


def register(spec: ExportSpec) -> None:
    REGISTRY[spec.resource] = spec


def _column(spec: ExportSpec, key: str) -> Column:
    column = spec.column(key)
    assert column is not None
    return column


def _attr(name: str) -> Callable[[ExportRecord], object]:
    return lambda r: getattr(r.row, name)


def _cols(*keys: str, optional: Sequence[str] = ()) -> tuple[Column, ...]:
    return tuple(Column(k, _attr(k)) for k in keys) + tuple(
        Column(k, _attr(k), default=False) for k in optional
    )


def _sensitive(resource: SensitiveResource) -> tuple[Column, ...]:
    """Cost total and margin of a sales-side record: optional, and only for callers who see
    them (ADR 0145)."""
    return (
        Column("cost_total", _attr("cost_total"), False, FieldClass.COST, resource),
        Column("margin_amount", _attr("margin_amount"), False, FieldClass.MARGIN, resource),
        Column("margin_pct", _attr("margin_pct"), False, FieldClass.MARGIN, resource),
    )


def _customer() -> Column:
    return Column("customer", lambda r: r.extra.get("customer_name"))


register(
    ExportSpec(
        ExportResource.PARTIES,
        Permission.MASTER_READ,
        _cols(
            "legal_name",
            "display_name",
            "roles",
            "country",
            "default_currency",
            "payment_terms_days",
            "is_active",
            optional=(
                "id",
                "website",
                "credit_limit_amount",
                "credit_limit_currency",
                "created_at",
            ),
        ),
        frozenset(
            {
                "q",
                "status",
                "role",
                "include_archived",
                "party_clauses",
                "party_ids",
                "roles_any",
                "registrations",
                "country",
                "include_inactive",
                "created_from",
                "created_to",
            }
        ),
    )
)
register(
    ExportSpec(
        ExportResource.PRODUCTS,
        Permission.MASTER_READ,
        _cols(
            "sku",
            "name",
            "category",
            "hs_code",
            "unit",
            "origin_country",
            "is_dg",
            optional=(
                "id",
                "description",
                "net_weight_per_unit",
                "weight_unit",
                "created_at",
                # PRD-03a (ADR 0082).
                "customs_description",
                "technical_name",
                "cas_number",
                "grade",
            ),
        ),
        frozenset(
            {
                "q",
                "category",
                "is_dg",
                "hs_chapter",
                "hs_chapter_empty",
                "created_from",
                "created_to",
            }
        ),
    )
)
register(
    ExportSpec(
        ExportResource.SHIPMENTS,
        Permission.TRADE_READ,
        (
            Column("ref", _attr("ref")),
            _customer(),
            *_cols(
                "trade_direction",
                # Status tracks (ADR 0071): the shipment's status, board phase and four tracks.
                "status",
                "phase",
                "ops_state",
                "documents_state",
                "money_state",
                "regulatory_state",
                "mode",
                "pol",
                "pod",
                "destination_country",
                "incoterm",
                "etd",
                "eta",
                "risk_level",
                optional=("id", "incoterm_place", "created_at"),
            ),
            Column("route", lambda r: f"{r.row.pol or '—'} → {r.row.pod or '—'}", False),
            Column("risk", _attr("risk_level"), False),
            Column("owner", lambda r: r.extra.get("owner_name"), False),
            Column(
                "value_amount", _attr("value_amount"), False, permission=Permission.FINANCE_READ
            ),
            Column(
                "value_currency", _attr("value_currency"), False, permission=Permission.FINANCE_READ
            ),
            Column(
                "value",
                lambda r: (
                    None
                    if r.row.value_amount is None
                    else f"{r.row.value_currency} {r.row.value_amount:f}"
                ),
                False,
                permission=Permission.FINANCE_READ,
            ),
        ),
        frozenset(
            {
                "q",
                "customer_id",
                "trade_direction",
                "destination_country",
                "etd_from",
                "etd_to",
                "created_from",
                "created_to",
            }
        ),
    )
)
register(
    ExportSpec(
        ExportResource.QUOTATIONS,
        Permission.TRADE_READ,
        (
            Column("ref", _attr("ref")),
            _customer(),
            *_cols(
                "status",
                "currency",
                "total_amount",
                "incoterm",
                "valid_until",
                optional=("id", "incoterm_place", "created_at"),
            ),
            *_sensitive(SensitiveResource.QUOTATION),
        ),
        frozenset({"q", "status", "customer_id", "created_from", "created_to"}),
    )
)
register(
    ExportSpec(
        ExportResource.SALES_ORDERS,
        Permission.TRADE_READ,
        (
            Column("ref", _attr("ref")),
            _customer(),
            *_cols(
                "status",
                "pi_number",
                "customer_po_number",
                "currency",
                "total_amount",
                "incoterm",
                optional=("id", "incoterm_place", "created_at"),
            ),
            *_sensitive(SensitiveResource.SALES_ORDER),
        ),
        frozenset({"q", "status", "customer_id", "created_from", "created_to"}),
    )
)
register(
    ExportSpec(
        ExportResource.INVOICES,
        Permission.FINANCE_READ,
        (
            Column("ref", _attr("ref")),
            _customer(),
            *_cols(
                "kind",
                "status",
                "currency",
                "total_amount",
                "outstanding_amount",
                "issue_date",
                "due_date",
                optional=("id", "pi_number", "created_at"),
            ),
        ),
        frozenset({"q", "status", "customer_id", "created_from", "created_to"}),
    )
)


register(
    ExportSpec(
        ExportResource.PRICE_LISTS,
        Permission.MASTER_READ,
        (
            Column("ref", _attr("ref")),
            *_cols(
                "name",
                "status",
                "currency",
                "incoterm",
                "valid_from",
                "valid_to",
                optional=("id", "incoterm_place", "countries", "created_at"),
            ),
        ),
        frozenset({"q", "status", "created_from", "created_to"}),
    )
)


# ---------------------------------------------------------------- cells


def safe_text(value: str) -> str:
    return "'" + value if value.startswith(_FORMULA_START) else value


def cell(value: object) -> Cell:
    """A value as a spreadsheet cell: exact numbers, UTC times, text that never runs."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int | Decimal):
        return value
    if isinstance(value, datetime):
        return value.astimezone(clock.now().tzinfo).replace(tzinfo=None)
    if isinstance(value, date):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, list | tuple):
        return safe_text("; ".join(str(v) for v in value))
    return safe_text(str(value))


def csv_text(value: Cell) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ") + "Z"
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


class _Writer:
    """Rows go straight to a spooled file (memory up to a few MB, then disk)."""

    def __init__(self, fmt: ExportFormat, spool: IO[bytes], headers: list[str]) -> None:
        self._fmt = fmt
        self._spool = spool
        if fmt is ExportFormat.CSV:
            self._text = io.TextIOWrapper(spool, encoding="utf-8-sig", newline="")
            self._csv = csv.writer(self._text)
            self._csv.writerow(headers)
        else:
            self._book = Workbook(write_only=True)
            self._sheet = self._book.create_sheet()
            self._sheet.append(headers)

    def rows(self, rows: list[list[Cell]]) -> None:
        if self._fmt is ExportFormat.CSV:
            self._csv.writerows([csv_text(v) for v in row] for row in rows)
        else:
            for row in rows:
                self._sheet.append(row)

    def close(self) -> None:
        if self._fmt is ExportFormat.CSV:
            self._text.flush()
            self._text.detach()
        else:
            self._book.save(self._spool)


def _query(filters: dict[str, Any]) -> ExportQuery:
    f = ExportFilters.model_validate(filters)
    return ExportQuery(
        q=f.q,
        statuses=tuple(f.status),
        customer_id=f.customer_id,
        role=f.role,
        party_clauses=tuple((c.field, c.op, tuple(c.values)) for c in f.party_clauses),
        party_ids=tuple(f.party_ids),
        roles_any=tuple(f.roles_any),
        registrations=f.registrations,
        country=f.country,
        destination_country=tuple(f.destination_country),
        etd_from=f.etd_from,
        etd_to=f.etd_to,
        category=f.category,
        hs_chapter=f.hs_chapter,
        hs_chapter_empty=f.hs_chapter_empty,
        is_dg=f.is_dg,
        trade_direction=f.trade_direction,
        created_from=f.created_from,
        created_to=f.created_to,
        include_archived=f.include_archived,
        include_inactive=f.include_inactive,
    )


def _label(resource: ExportResource, report: str | None) -> str:
    if report is not None:
        return copy.REPORT_TITLES.get(report, copy.EXPORT_RESOURCE_LABELS["report"])
    return copy.EXPORT_RESOURCE_LABELS[resource.value]


def _read(row: ExportJob, now: datetime | None = None) -> ExportRead:
    read = ExportRead.model_validate(row)
    read.resource_label = _label(read.resource, row.report)
    # Project expiry on reads without changing the ready row the cleanup timer still needs.
    if (
        read.status == ExportStatus.READY
        and read.expires_at is not None
        and read.expires_at <= (now or clock.now())
    ):
        read.status = ExportStatus.EXPIRED
    return read


def _hidden_columns(job: ExportJob, policy: AccessPolicy) -> builtins.list[str]:
    """Columns of a report export the caller's field policy may not see (ADR 0145)."""
    if job.report is None:
        spec = REGISTRY[ExportResource(job.resource)]
        return [c.key for c in spec.columns if c.key in job.columns and not c.visible_to(policy)]
    report = CATALOGUE[ReportKey(job.report)]
    vis = report_visibility(policy, report)
    return [
        c.key
        for c in report.columns
        if c.key in job.columns and not vis.allows(c.sensitivity, c.field_class)
    ]


# ---------------------------------------------------------------- API


@dataclass(frozen=True)
class ExportSettings:
    max_rows: int
    ttl: timedelta
    signed_url_ttl: timedelta
    batch_size: int = 500


def export_settings(settings: Settings) -> ExportSettings:
    return ExportSettings(
        max_rows=settings.export_max_rows,
        ttl=timedelta(days=settings.export_ttl_days),
        signed_url_ttl=timedelta(seconds=settings.export_signed_url_ttl_s),
    )


class ExportService:
    def __init__(
        self,
        ctx: TenantContext,
        permissions: frozenset[Permission],
        exports: ExportRepository,
        audit: AuditRepository,
        events: EventRepository,
        queue: TaskQueue,
        storage: ObjectStorage,
        settings: ExportSettings,
        reports: ReportService | None = None,
        policy: AccessPolicy | None = None,
    ) -> None:
        self._ctx = ctx
        self._permissions = permissions
        self._policy = policy if policy is not None else AccessPolicy.build(permissions)
        self._exports = exports
        self._audit = audit
        self._events = events
        self._queue = queue
        self._storage = storage
        self._settings = settings
        self._reports = reports

    def resources(self) -> builtins.list[ExportResourceRead]:
        return [
            ExportResourceRead(
                resource=spec.resource,
                label=copy.EXPORT_RESOURCE_LABELS[spec.resource.value],
                columns=[
                    ExportColumnRead(key=c.key, label=c.label, default=c.default)
                    for c in spec.columns
                    if c.visible_to(self._policy)
                ],
                filters=sorted(spec.filters),
            )
            for spec in REGISTRY.values()
            if spec.permission in self._permissions
        ]

    async def create(self, data: ExportCreate) -> ExportRead:
        if data.report is not None:
            return await self._create_report(data, data.report)
        assert data.resource is not None
        spec = REGISTRY[data.resource]
        if spec.permission not in self._permissions:
            raise PermissionDeniedError(
                copy.RECORDS["no_access"], context={"permission": spec.permission.value}
            )
        columns = data.columns or spec.defaults
        unknown = [c for c in columns if spec.column(c) is None]
        if unknown:
            raise ValidationFailedError(
                copy.EXPORTS["unknown_column"].format(columns=", ".join(unknown)),
                details={"field": "columns", "unknown": unknown},
            )
        hidden = [c for c in columns if not _column(spec, c).visible_to(self._policy)]
        if hidden:
            raise PermissionDeniedError(
                copy.COMPOSE["costs_hidden"],
                details={"code": "costs_hidden", "field": "columns", "hidden": hidden},
            )
        filters = data.list_filters().model_dump(mode="json", exclude_defaults=True)
        if data.resource == ExportResource.PARTIES:
            ensure_can_see_archived(self._permissions, bool(filters.get("include_archived")))
            if not filters.get("include_archived") and any(
                c["field"] == "status" and "archived" in c["values"]
                for c in filters.get("party_clauses", [])
            ):
                raise ValidationFailedError(
                    copy.EXPORTS["unknown_filter"].format(filters="archived")
                )
        stray = sorted(set(filters) - spec.filters)
        if data.resource == ExportResource.PARTIES and set(filters.get("status", [])) - {
            "active",
            "inactive",
        }:
            stray.append("status")
        if stray:
            raise ValidationFailedError(
                copy.EXPORTS["unknown_filter"].format(filters=", ".join(stray)),
                details={"field": "filters", "unknown": stray},
            )
        rows = await self._exports.count(data.resource, _query(filters))
        if rows > self._settings.max_rows:
            raise ValidationFailedError(
                copy.EXPORTS["too_many_rows"].format(rows=rows, limit=self._settings.max_rows),
                details={"code": "too_many_rows", "rows": rows, "limit": self._settings.max_rows},
            )
        job = await self._exports.add(
            ExportJob(
                entity_access=sorted(self._ctx.entity_scope)
                if self._ctx.entity_scope is not None
                else None,
                tenant_id=self._ctx.tenant_id,
                resource=data.resource.value,
                format=data.format.value,
                filters=filters,
                columns=list(dict.fromkeys(columns)),
                status=ExportStatus.QUEUED.value,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        return await self._queued(job)

    async def _create_report(self, data: ExportCreate, key: ReportKey) -> ExportRead:
        """A report export: validated as the requester sees the report (ADR 0111)."""
        if self._reports is None:  # pragma: no cover - wiring error
            raise RuntimeError("the report service is not wired")
        prep = await self._reports.prepare(
            key.value, filters=data.filters, group_by=data.group_by, sort=data.sort
        )
        shown = [c.key for c in prep.report.columns]
        columns = data.columns or shown
        unknown = [c for c in columns if c not in shown]
        if unknown:
            hidden = [c for c in unknown if CATALOGUE[key].column(c) is not None]
            message = copy.REPORTS["columns_hidden"] if hidden else copy.EXPORTS["unknown_column"]
            raise ValidationFailedError(
                message.format(columns=", ".join(unknown)),
                details={"field": "columns", "unknown": unknown},
            )
        rows = await self._reports.count(prep)
        limit = (
            min(self._settings.max_rows, REPORT_PDF_MAX_ROWS)
            if data.format is ExportFormat.PDF
            else self._settings.max_rows
        )
        if rows > limit:
            template = (
                copy.REPORTS["pdf_too_many_rows"]
                if data.format is ExportFormat.PDF
                else copy.EXPORTS["too_many_rows"]
            )
            raise ValidationFailedError(
                template.format(rows=rows, limit=limit),
                details={"code": "too_many_rows", "rows": rows, "limit": limit},
            )
        request = prep.request
        job = await self._exports.add(
            ExportJob(
                entity_access=sorted(self._ctx.entity_scope)
                if self._ctx.entity_scope is not None
                else None,
                tenant_id=self._ctx.tenant_id,
                resource=ExportResource.REPORT.value,
                report=key.value,
                format=data.format.value,
                filters=request.filters_json(),
                columns=list(dict.fromkeys(columns)),
                group_by=request.group.key if request.group is not None else None,
                sort=str(request.sort),
                status=ExportStatus.QUEUED.value,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        return await self._queued(job)

    async def _queued(self, job: ExportJob) -> ExportRead:
        await self._exports.refresh(job)
        label = _label(ExportResource(job.resource), job.report)
        await self._audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=job.id,
            summary=copy.RECORD_EVENT_LINES["export.requested"].format(resource_label=label),
            changes={
                "columns": {"from": None, "to": job.columns},
                "filters": {"from": None, "to": job.filters},
            },
        )
        await self._events.append(
            self._ctx,
            type="export.requested",
            subject_type=SUBJECT,
            subject_id=job.id,
            payload={
                "resource": job.resource,
                "report": job.report,
                "resource_label": label,
                "format": job.format,
            },
        )
        ctx, export_id = self._ctx, str(job.id)

        async def start() -> None:
            await self._queue.enqueue(
                EXPORT_TASK, ctx, {"export_id": export_id}, queue=TaskQueueName.DEFAULT
            )

        self._exports.after_commit(start)
        return _read(job)

    async def get(self, export_id: uuid.UUID) -> ExportRead:
        job = await self._visible(export_id)
        if job.resource == ExportResource.PARTIES:
            ensure_can_see_archived(self._permissions, bool(job.filters.get("include_archived")))
        now = clock.now()
        read = _read(job, now)
        if read.status != ExportStatus.READY or job.storage_key is None:
            return read
        allowed = (
            may_open(CATALOGUE[ReportKey(job.report)], self._permissions)
            if job.report is not None
            else REGISTRY[ExportResource(job.resource)].permission in self._permissions
        )
        if not allowed:
            raise PermissionDeniedError(copy.RECORDS["no_access"])
        hidden = _hidden_columns(job, self._policy)
        if hidden:
            raise PermissionDeniedError(
                copy.REPORTS["export_hidden"],
                details={"code": "costs_hidden", "columns": hidden},
            )
        ttl = self._settings.signed_url_ttl
        if read.expires_at is not None:
            # Object storage signs in whole seconds. Never round up past retention.
            ttl = min(ttl, timedelta(seconds=int((read.expires_at - now).total_seconds())))
            if not ttl:
                return read
        # API-relative location. Possession of this path never grants access.
        read.download_url = f"/exports/{job.id}/download"
        read.download_expires_at = now + ttl
        return read

    async def download(self, export_id: uuid.UUID) -> bytes:
        read = await self.get(export_id)
        if not read.download_url:
            raise NotFoundError(copy.EXPORTS["not_found"])
        job = await self._visible(export_id)
        if job.storage_key is None:
            raise NotFoundError(copy.EXPORTS["not_found"])
        return await self._storage.get(self._ctx, job.storage_key)

    async def list(self, *, cursor: str | None, limit: int | None) -> Page[ExportRead]:
        if self._ctx.actor_id is None:  # pragma: no cover - people list their exports
            return Page(items=[])
        rows, next_cursor = await self._exports.mine(self._ctx.actor_id, cursor=cursor, limit=limit)
        return Page(items=[_read(r) for r in rows], next_cursor=next_cursor)

    async def _visible(self, export_id: uuid.UUID) -> ExportJob:
        job = await self._exports.get(export_id)
        scope = self._ctx.entity_scope
        snapshot = sorted(scope) if scope is not None else None
        if (
            job is None
            or job.entity_access != snapshot
            or (
                job.created_by != self._ctx.actor_id
                and Permission.RECORDS_ARCHIVED not in self._permissions
            )
        ):
            raise NotFoundError(copy.EXPORTS["not_found"], context={"export_id": str(export_id)})
        return job


# ---------------------------------------------------------------- the job


def _layout(prep: PreparedReport, columns: builtins.list[Any], totals: Any) -> ReportLayout:
    generated = clock.now().astimezone(prep.zone)
    return ReportLayout(
        title=prep.report.title,
        columns=columns,
        group=prep.request.group,
        base_currency=prep.base_currency,
        zone=prep.zone,
        about=prep.about(totals, generated=generated),
        notes=prep.notes(totals),
        meta_line=prep.meta_line(generated=generated),
    )


@dataclass
class _Result:
    rows: int = 0
    payload: bytes = b""
    columns: list[str] = field(default_factory=list)
    mime_type: str = ""
    extension: str = ""
    # Report columns the requester may no longer see: left out of the file.
    dropped: list[str] = field(default_factory=list)


class ExportGrewOverLimitError(Exception):
    """More rows now match the query than were permitted at submission."""


class ExportRefusedError(Exception):
    """The requester may no longer run this export (left the workspace, lost access)."""


@dataclass(frozen=True)
class _ReportJob:
    key: ReportKey
    filters: dict[str, Any]
    columns: list[str]
    group_by: str | None
    sort: str | None
    requested_by: uuid.UUID | None


async def _requester_policy(u: ExportUnit, requested_by: uuid.UUID | None) -> AccessPolicy:
    """The requester's access now (not when they asked), custom role included: a report file
    never holds what their current role may not see (ADR 0111, 0145)."""
    member = await u.memberships.get_by_user(requested_by) if requested_by else None
    if member is None or member.status != MembershipStatus.ACTIVE.value:
        raise ExportRefusedError("member_inactive")
    policy, _ = await membership_access(u.custom_roles, member)
    return policy


class ExportJobs:
    def __init__(
        self,
        scope: ExportScope,
        storage: ObjectStorage,
        settings: ExportSettings,
        pdf: PdfRenderer | None = None,
    ) -> None:
        self._scope = scope
        self._storage = storage
        self._settings = settings
        self._pdf = pdf

    async def run(self, ctx: TenantContext, export_id: uuid.UUID) -> str:
        async with self._scope(ctx) as u:
            job = await u.exports.get_for_update(export_id)
            if job is None:
                return "missing"
            if job.status not in (ExportStatus.QUEUED, ExportStatus.RUNNING):
                return job.status
            job.status = ExportStatus.RUNNING.value
            job.started_at = clock.now()
            resource, fmt = ExportResource(job.resource), ExportFormat(job.format)
            filters, columns = dict(job.filters), list(job.columns)
            requested_by = job.created_by
            member = await u.memberships.get_by_user(requested_by) if requested_by else None
            active = member is not None and member.status == MembershipStatus.ACTIVE.value
            current = None
            list_allowed = False
            if active and member is not None:
                current, _ = await member_entities(u.exports.db, member)
                if job.report is None:
                    policy, _ = await membership_access(u.custom_roles, member)
                    list_allowed = REGISTRY[
                        resource
                    ].permission in policy.permissions and not _hidden_columns(job, policy)
            original = None if job.entity_access is None else frozenset(job.entity_access)
            report = (
                _ReportJob(
                    ReportKey(job.report),
                    filters,
                    columns,
                    job.group_by,
                    job.sort,
                    requested_by,
                )
                if job.report is not None
                else None
            )
        label = _label(resource, report.key.value if report else None)
        try:
            if not active or original != current:
                raise ExportRefusedError("requester_scope_changed")
            if ctx.entity_scope is not None and ctx.entity_scope != current:
                raise ExportRefusedError("queue_scope_changed")
            ctx = ctx.model_copy(update={"entity_scope": current})
            if report is not None:
                result = await self._write_report(ctx, fmt, report)
            else:
                if not list_allowed:
                    raise ExportRefusedError("requester_access_changed")
                if resource == ExportResource.PARTIES and filters.get("include_archived"):
                    async with self._scope(ctx) as u:
                        policy = await _requester_policy(u, requested_by)
                        if (
                            not {Permission.RECORDS_ARCHIVED, REGISTRY[resource].permission}
                            <= policy.permissions
                        ):
                            raise ExportRefusedError("Archived party access changed")
                result = await self._write(ctx, resource, fmt, filters, columns)
            stamp = clock.now().strftime("%Y%m%d-%H%M")
            name = report.key.value if report is not None else resource.value
            file_name = f"{name}-{stamp}{result.extension}"
            key = f"{STORAGE_PREFIX}{export_id}{result.extension}"
            await self._storage.put(ctx, key, result.payload, result.mime_type)
        except ExportGrewOverLimitError:
            await self._fail(
                ctx,
                export_id,
                requested_by,
                label,
                copy.EXPORTS["grew_over_limit"].format(limit=self._settings.max_rows),
            )
            return ExportStatus.FAILED.value
        except ExportRefusedError as exc:
            log.warning("export_refused", export_id=str(export_id), reason=str(exc))
            await self._fail(ctx, export_id, requested_by, label, copy.REPORTS["export_refused"])
            return ExportStatus.FAILED.value
        except Exception as exc:
            log.error("export_failed", export_id=str(export_id), error_type=type(exc).__name__)
            await self._fail(ctx, export_id, requested_by, label, copy.EXPORTS["failed"])
            raise
        now = clock.now()
        expires = now + self._settings.ttl
        async with self._scope(ctx) as u:
            job = await u.exports.get_for_update(export_id)
            assert job is not None
            job.status = ExportStatus.READY.value
            # Download authorization must check the columns actually written.
            if result.dropped:
                job.columns = [key for key in job.columns if key not in result.dropped]
            job.row_count = result.rows
            job.size_bytes = len(result.payload)
            job.storage_key = key
            job.file_name = file_name
            job.finished_at = now
            job.expires_at = expires
            await u.timers.schedule(
                tenant_id=ctx.tenant_id,
                kind=RecordTimer.EXPORT_EXPIRE.value,
                subject_type=SUBJECT,
                subject_id=export_id,
                due_at=expires,
                dedupe_key=f"{RecordTimer.EXPORT_EXPIRE.value}:{export_id}",
            )
            await u.audit.record(
                ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=export_id,
                summary=copy.RECORD_EVENT_LINES["export.completed"].format(resource_label=label),
                changes={
                    "status": {"from": "running", "to": "ready"},
                    "row_count": {"from": None, "to": result.rows},
                    "sha256": {"from": None, "to": hashlib.sha256(result.payload).hexdigest()},
                    **(
                        {"columns_left_out": {"from": None, "to": result.dropped}}
                        if result.dropped
                        else {}
                    ),
                },
            )
            await u.events.append(
                ctx,
                type="export.completed",
                subject_type=SUBJECT,
                subject_id=export_id,
                payload={
                    "resource": resource.value,
                    "report": report.key.value if report is not None else None,
                    "resource_label": label,
                    "rows": result.rows,
                    "requested_by": str(requested_by) if requested_by else None,
                    "audience_user_ids": [str(requested_by)] if requested_by else [],
                },
            )
        log.info("export_ready", export_id=str(export_id), rows=result.rows)
        return ExportStatus.READY.value

    async def _write(
        self,
        ctx: TenantContext,
        resource: ExportResource,
        fmt: ExportFormat,
        filters: dict[str, Any],
        columns: list[str],
    ) -> _Result:
        spec = REGISTRY[resource]
        chosen = [c for c in (spec.column(k) for k in columns) if c is not None]
        result = _Result(columns=[c.key for c in chosen])
        with tempfile.SpooledTemporaryFile(max_size=8 * 2**20) as spool:
            writer = _Writer(fmt, spool, [c.label for c in chosen])
            async with self._scope(ctx) as u:
                async for batch in u.exports.stream(
                    resource,
                    _query(filters),
                    # The matching set can grow after submission. Check the same
                    # cursor that supplies the file to avoid a second count race.
                    max_rows=self._settings.max_rows + 1,
                    batch=self._settings.batch_size,
                ):
                    if result.rows + len(batch) > self._settings.max_rows:
                        writer.close()
                        raise ExportGrewOverLimitError
                    writer.rows([[cell(c.read(r)) for c in chosen] for r in batch])
                    result.rows += len(batch)
            writer.close()
            spool.seek(0)
            # TODO(verify): multipart upload through the storage port for very large files.
            result.payload = spool.read()
        result.mime_type = _MIME[fmt]
        result.extension = f".{fmt.value}"
        return result

    async def _write_report(
        self, ctx: TenantContext, fmt: ExportFormat, job: _ReportJob
    ) -> _Result:
        """Walk the report with the requester's current visibility into a typed file."""
        limit = self._settings.max_rows
        if fmt is ExportFormat.PDF:
            limit = min(limit, REPORT_PDF_MAX_ROWS)
        with tempfile.SpooledTemporaryFile(max_size=8 * 2**20) as spool:
            async with self._scope(ctx) as u:
                policy = await _requester_policy(u, job.requested_by)
                service = ReportService(
                    ctx, policy.permissions, u.reports, u.tenants, policy=policy
                )
                try:
                    prep = await service.prepare(
                        job.key.value, filters=job.filters, group_by=job.group_by, sort=job.sort
                    )
                except (ValidationFailedError, PermissionDeniedError, NotFoundError) as exc:
                    raise ExportRefusedError(type(exc).__name__) from exc
                shown = {c.key: c for c in prep.report.columns}
                chosen = [shown[k] for k in job.columns if k in shown]
                dropped = [k for k in job.columns if k not in shown]
                totals = await service.all_totals(prep)
                builder = ReportFileBuilder(
                    fmt,
                    _layout(prep, chosen, totals),
                    spool,
                    group_totals={g.key: g.aggregate for g in totals.groups},
                    group_labels={
                        g.key: prep.group_label(g.label) or copy.REPORTS["none"]
                        for g in totals.groups
                    },
                )
                async for batch in service.stream(prep, batch=REPORT_EXPORT_BATCH, max_rows=limit):
                    builder.add(batch)
            rendered = await builder.finish(totals.total, self._pdf)
        return _Result(
            rows=builder.rows_written,
            payload=rendered.data,
            columns=[c.key for c in chosen],
            mime_type=rendered.mime_type,
            extension=rendered.extension,
            dropped=dropped,
        )

    async def _fail(
        self,
        ctx: TenantContext,
        export_id: uuid.UUID,
        requested_by: uuid.UUID | None,
        label: str,
        error: str,
    ) -> None:
        async with self._scope(ctx) as u:
            job = await u.exports.get_for_update(export_id)
            if job is None:
                return
            job.status = ExportStatus.FAILED.value
            job.error = error
            job.finished_at = clock.now()
            await u.events.append(
                ctx,
                type="export.failed",
                subject_type=SUBJECT,
                subject_id=export_id,
                payload={
                    "resource": job.resource,
                    "report": job.report,
                    "resource_label": label,
                    "audience_user_ids": [str(requested_by)] if requested_by else [],
                },
            )


async def expire_export(
    ctx: TenantContext, exports: ExportRepository, storage: ObjectStorage, export_id: uuid.UUID
) -> str:
    """The `export.expire` timer: delete the file, keep the row as history."""
    job = await exports.get_for_update(export_id)
    if job is None or job.status != ExportStatus.READY.value:
        return job.status if job else "missing"
    if job.storage_key:
        await storage.delete(ctx, [job.storage_key])
    job.status = ExportStatus.EXPIRED.value
    job.storage_key = None
    await exports.flush()
    return ExportStatus.EXPIRED.value
