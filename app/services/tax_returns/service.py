"""Tax returns read back for the refund pre-check (#864; India: GSTR-1 Table 6A against the IGST
refund claims).

A person uploads the return downloaded from the tax portal. The kind comes from the packs of the
workspace's entities; the pack's pure `parse` reads the file; the return's tax id must be a live
registration of exactly one entity, whose pack must declare the kind. The lines are stored as a
new version for (kind, tax id, period), superseding the previous one, which is kept; the same file
again changes nothing. The check is computed on every read from the current upload and the
entity's open refund claims (never stored): records change. Nothing is filed or sent anywhere.
"""

from __future__ import annotations

import calendar
import hashlib
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol

import anyio
import anyio.to_thread

from app.core import clock
from app.core.constants import AuditAction
from app.core.copy.tax_return_blockers import TAX_RETURN_BLOCKERS
from app.core.copy.tax_returns import TAX_RETURN_EVENTS, TAX_RETURNS
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.payment_constants import IncentiveStatus
from app.core.tenancy import TenantContext
from app.db.entities import EntityForbiddenError
from app.models.tax_return import TaxReturnLine, TaxReturnUpload
from app.packs.base import CountryPack
from app.packs.gov_files import GovFileFormat
from app.packs.registry import get_pack
from app.packs.tax_returns import (
    TaxReturnFormatError,
    TaxReturnHeader,
    TaxReturnKind,
    TaxReturnParsed,
    TaxReturnWorkbookParse,
)
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.entity import LegalEntityRepository
from app.repositories.tax_return import (
    OpenClaim,
    TaxReturnLineRepository,
    TaxReturnRepository,
    TaxReturnUploadConflictError,
)
from app.schemas.pagination import Page
from app.schemas.tax_returns import (
    GstinSource,
    TaxReturnCheckCounts,
    TaxReturnCheckRead,
    TaxReturnCheckRow,
    TaxReturnLineRead,
    TaxReturnMatchStatus,
    TaxReturnUploadRead,
    TaxReturnUploadResult,
)
from app.services.entity_support import resolve_entity
from app.services.gov_files.service import pack_label
from app.services.imports.tabular import XLSX_MAGIC, TabularError, read_sheet_rows
from app.services.payments.shipping_bills import ShippingBillDirectory
from app.services.tax_returns.matcher import ClaimCandidate, finish, match, no_return

log = get_logger("tax_returns")

SUBJECT: Final = "tax_return_upload"
UPLOADED: Final = "tax_return.uploaded"
MAX_BYTES: Final = 5 * 1024 * 1024  # as gov_files.service.MAX_BYTES
# The claims the check covers: open, not yet paid out or closed (orchestrator s16 decision).
OPEN_STATUSES: Final = (
    IncentiveStatus.ELIGIBLE.value,
    IncentiveStatus.BLOCKED.value,
    IncentiveStatus.CLAIMED.value,
)
_SPREADSHEET_NAMES: Final = (".xlsx", ".xls", ".xlsm", ".csv", ".zip")
_OLE_MAGIC: Final = b"\xd0\xcf\x11\xe0"  # legacy .xls
# --- #882 offline-tool workbook: the limits of a worksheet read. The official GSTR-1 template is
# ~6.7 MiB empty (55 MiB unpacked), so a workbook may be larger than a JSON.
WORKBOOK_MAX_BYTES: Final = 25 * 1024 * 1024
WORKBOOK_MAX_UNPACKED_BYTES: Final = 256 * 1024 * 1024
WORKBOOK_MAX_ROWS: Final = 5000
WORKBOOK_MAX_COLUMNS: Final = 20


def _error(key: str, message: str | None = None, **details: Any) -> UnprocessableError:
    return UnprocessableError(message or TAX_RETURNS[key], details={"code": key, **details})


def _unreadable(reason: str, detail: str) -> UnprocessableError:
    return _error(
        "tax_return_unreadable",
        TAX_RETURNS["tax_return_unreadable"].format(detail=detail),
        reason=reason,
    )


def _tax_id(value: str | None) -> str | None:
    return (value.strip().upper() or None) if value is not None else None


def _upload_read(upload: TaxReturnUpload) -> TaxReturnUploadRead:
    return TaxReturnUploadRead.model_validate(upload)


def _upload_result(upload: TaxReturnUpload, warnings: Sequence[str]) -> TaxReturnUploadResult:
    """--- #882 the upload with the parser's warnings."""
    return TaxReturnUploadResult.model_validate(
        {**_upload_read(upload).model_dump(), "warnings": list(warnings)}
    )


def _month(period: str) -> tuple[date, date]:
    year, month = int(period[:4]), int(period[5:7])
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _unclaimed(row: TaxReturnCheckRow) -> bool:
    """A return line no claim matched."""
    return row.status is TaxReturnMatchStatus.NOT_IN_RECORDS


def _stamp(
    row: TaxReturnCheckRow,
    sources: dict[uuid.UUID, tuple[str | None, GstinSource]],
    tax_id: str | None,
) -> dict[str, Any]:
    """The GSTIN and source to set on a row: a claim's own; a lone return line's upload."""
    if row.claim_id is None:
        return {"gstin": tax_id, "gstin_source": None}
    gstin, source = sources[row.claim_id]
    return {"gstin": gstin, "gstin_source": source}


def _resolve_gstin(
    open_claim: OpenClaim,
    candidate: ClaimCandidate,
    registrations: list[tuple[str, uuid.UUID | None]],
) -> tuple[str | None, GstinSource]:
    """The claim's exporter tax id and where it came from (#919)."""
    return resolve_exporter_gstin(candidate.gstin, open_claim.bill_from_location_id, registrations)


def resolve_exporter_gstin(
    declared_gstin: str | None,
    bill_from_location_id: uuid.UUID | None,
    registrations: list[tuple[str, uuid.UUID | None]],
) -> tuple[str | None, GstinSource]:
    """The exporter tax id of a shipping bill and where it came from (#919): the declared one
    when it is a live registration of the entity (another company's or a mistyped one is
    ignored), the registration of the branch its invoice bills from, the entity's only
    registration, else unknown (pooled)."""
    declared = declared_gstin.strip().upper() if declared_gstin else None
    if declared and any(n == declared for n, _ in registrations):
        return declared, GstinSource.SHIPPING_BILL
    at_branch = [n for n, loc in registrations if loc == bill_from_location_id]
    if bill_from_location_id is not None and len(at_branch) == 1:
        return at_branch[0], GstinSource.INVOICE_LOCATION
    if len(registrations) == 1:
        return registrations[0][0], GstinSource.ONLY_REGISTRATION
    return None, GstinSource.POOLED


# --- #881 pre-check blockers
class ClaimReevaluator(Protocol):
    """Re-runs the claims' blocker rules (`IncentiveService.reevaluate`, #880)."""

    async def reevaluate(
        self, claim_ids: Sequence[uuid.UUID], *, because: str
    ) -> list[uuid.UUID]: ...


# --- end #881


class TaxReturnService:
    def __init__(
        self,
        ctx: TenantContext,
        uploads: TaxReturnRepository,
        lines: TaxReturnLineRepository,
        entities: LegalEntityRepository,
        bills: ShippingBillDirectory,
        audit: AuditRepository,
        events: EventRepository,
        claims: ClaimReevaluator | None = None,  # --- #881 pre-check blockers
    ) -> None:
        self._ctx = ctx
        self._uploads = uploads
        self._lines = lines
        self._entities = entities
        self._bills = bills
        self._audit = audit
        self._events = events
        self._claims = claims  # --- #881 pre-check blockers

    # ================================================================ kinds

    async def _declared(self, code: str, on: date) -> TaxReturnKind:
        """A kind some live entity's pack declares (422 `tax_return_kind_unknown`)."""
        countries = dict.fromkeys(
            e.country.strip().upper() for e in await self._entities.all_live()
        )
        for country in countries:
            kind = get_pack(country).tax_return_kind(code, on)
            if kind is not None:
                return kind
        raise _error("tax_return_kind_unknown", kind_code=code)

    async def _entity_pack(self, entity_id: uuid.UUID) -> CountryPack | None:
        entity = await self._entities.get_live(entity_id)
        return get_pack(entity.country) if entity is not None else None

    def _require_scope(self, entity_id: uuid.UUID) -> None:
        if not self._uploads.in_scope(entity_id):
            raise EntityForbiddenError(entity_id)

    # ================================================================ upload

    def _parse(
        self,
        kind: TaxReturnKind,
        filename: str,
        data: bytes,
        header: TaxReturnHeader | None = None,  # --- #882 from the form, when both were sent
    ) -> TaxReturnParsed:
        # --- #882 offline-tool workbook: its own size limit
        base = filename.lower().rsplit("/", 1)[-1]
        workbook = (
            kind.parse_workbook is not None
            and kind.workbook_sheet is not None
            and data.startswith(XLSX_MAGIC)
            and base.endswith(".xlsx")
        )
        limit = WORKBOOK_MAX_BYTES if workbook else MAX_BYTES
        if len(data) > limit:
            raise _error(
                "tax_return_too_large",
                TAX_RETURNS["tax_return_too_large"].format(limit_mb=limit // 2**20),
            )
        if not data.strip():
            raise _unreadable("empty", TAX_RETURNS["reason_empty"])
        if workbook and kind.parse_workbook is not None and kind.workbook_sheet is not None:
            return self._parse_workbook(
                kind, kind.workbook_sheet, kind.parse_workbook, data, header
            )
        # --- end #882
        if kind.format is GovFileFormat.JSON and (
            data.startswith((XLSX_MAGIC, _OLE_MAGIC))
            or filename.lower().rsplit("/", 1)[-1].endswith(_SPREADSHEET_NAMES)
        ):
            # --- #882: a kind that also reads a workbook names both files
            message = (
                TAX_RETURNS["tax_return_format_workbook"].format(name=kind.name)
                if kind.parse_workbook is not None
                else TAX_RETURNS["tax_return_format"].format(
                    name=kind.name, format=kind.format.value.upper()
                )
            )
            raise _error("tax_return_format", message, format=kind.format.value)
        try:
            return kind.parse(data)
        except TaxReturnFormatError as err:
            raise _unreadable(err.code, err.detail) from err
        except Exception as err:
            # The pack's reader choked on a malformed or hostile file (nesting too deep, ...).
            # Log the class only, never the content.
            log.info("tax_return_parse_failed", kind_code=kind.code, error=type(err).__name__)
            raise _unreadable("unreadable", TAX_RETURNS["reason_unreadable"]) from err

    # --- #882 offline-tool workbook
    def _parse_workbook(
        self,
        kind: TaxReturnKind,
        sheet: str,
        parse: TaxReturnWorkbookParse,
        data: bytes,
        header: TaxReturnHeader | None,
    ) -> TaxReturnParsed:
        """The kind's worksheet read by name and parsed by the pack; the header from the form."""
        if header is None:
            raise _error("tax_return_header_required")
        try:
            rows = read_sheet_rows(
                data,
                sheet,
                max_rows=WORKBOOK_MAX_ROWS,
                max_columns=WORKBOOK_MAX_COLUMNS,
                max_unpacked_bytes=WORKBOOK_MAX_UNPACKED_BYTES,
            )
        except TabularError as err:
            log.info("tax_return_workbook_unreadable", kind_code=kind.code, error=err.code)
            if err.code == "unpacked_too_large":
                raise _unreadable(
                    "unpacked_too_large",
                    TAX_RETURNS["reason_unpacked_too_large"].format(
                        limit_mb=WORKBOOK_MAX_UNPACKED_BYTES // 2**20
                    ),
                ) from err
            if err.code == "too_many_rows":
                raise _unreadable(
                    "too_many_lines",
                    TAX_RETURNS["reason_too_many_rows"].format(
                        sheet=sheet, limit=WORKBOOK_MAX_ROWS
                    ),
                ) from err
            raise _unreadable("unreadable", TAX_RETURNS["reason_unreadable"]) from err
        if rows is None:
            raise _unreadable(
                "no_export_sheet", TAX_RETURNS["reason_no_export_sheet"].format(sheet=sheet)
            )
        try:
            return parse(rows, header)
        except TaxReturnFormatError as err:
            raise _unreadable(err.code, err.detail) from err
        except Exception as err:
            log.info("tax_return_parse_failed", kind_code=kind.code, error=type(err).__name__)
            raise _unreadable("unreadable", TAX_RETURNS["reason_unreadable"]) from err

    async def upload(
        self,
        kind_code: str,
        filename: str,
        data: bytes,
        *,
        tax_id: str | None = None,  # --- #882 the form's GSTIN and period
        period: str | None = None,
    ) -> tuple[TaxReturnUploadResult, bool]:
        """Store the return as the new current version; `(upload, created)`. The same file as the
        current version returns that version and stores nothing. A workbook names neither filer
        nor period, so the form gives both (#882); a JSON sent with them must agree."""
        today = clock.now().date()
        code = kind_code.strip().upper()
        declared = await self._declared(code, today)
        form_tax_id = _tax_id(tax_id)
        form_period = period.strip() if period is not None and period.strip() else None
        header = (
            TaxReturnHeader(tax_id=form_tax_id, period=form_period)
            if form_tax_id is not None and form_period is not None
            else None
        )
        # Off the event loop: reading a workbook is CPU-bound (#882).
        parsed = await anyio.to_thread.run_sync(self._parse, declared, filename, data, header)
        if (form_tax_id is not None and form_tax_id != parsed.header.tax_id) or (
            form_period is not None and form_period != parsed.header.period
        ):
            raise _error(
                "tax_return_header_mismatch",
                TAX_RETURNS["tax_return_header_mismatch"].format(
                    file_tax_id=parsed.header.tax_id,
                    file_period=parsed.header.period,
                    tax_id=form_tax_id or parsed.header.tax_id,
                    period=form_period or parsed.header.period,
                ),
                file_tax_id=parsed.header.tax_id,
                file_period=parsed.header.period,
                tax_id=form_tax_id,
                period=form_period,
            )
        # --- end #882
        tax_id = parsed.header.tax_id
        holders = await self._uploads.entities_with_tax_id(declared.tax_id_type, tax_id)
        if not holders:
            raise _error(
                "tax_return_tax_id_unknown",
                TAX_RETURNS["tax_return_tax_id_unknown"].format(
                    type=declared.tax_id_type, tax_id=tax_id
                ),
                tax_id=tax_id,
            )
        if len(holders) > 1:
            raise _error(
                "tax_return_tax_id_ambiguous",
                TAX_RETURNS["tax_return_tax_id_ambiguous"].format(
                    type=declared.tax_id_type, tax_id=tax_id
                ),
                tax_id=tax_id,
            )
        entity_id = holders[0]
        self._require_scope(entity_id)
        pack = await self._entity_pack(entity_id)
        kind = pack.tax_return_kind(code, today) if pack is not None else None
        if pack is None or kind is None:
            raise _error("tax_return_kind_unknown", kind_code=code)

        sha256 = hashlib.sha256(data).hexdigest()
        period = parsed.header.period
        current = await self._uploads.current(
            kind_code=kind.code, tax_id=tax_id, period=period, lock=True
        )
        if current is not None and current.sha256 == sha256:
            return _upload_result(current, parsed.warnings), False
        version = await self._uploads.last_version(
            kind_code=kind.code, tax_id=tax_id, period=period
        )
        upload_id = new_id()
        upload = TaxReturnUpload(
            id=upload_id,
            tenant_id=self._ctx.tenant_id,
            entity_id=entity_id,
            # Every pack's label fits the column, untruncated (test_tax_return_kinds).
            pack_code=pack_label(pack),
            kind_code=kind.code,
            tax_id=tax_id,
            period=period,
            version=version + 1,
            filename=(filename.rsplit("/", 1)[-1] or "upload")[:255],
            sha256=sha256,
            line_count=len(parsed.lines),
            created_by=self._ctx.actor_id,
            updated_by=self._ctx.actor_id,
        )
        lines = [
            TaxReturnLine(
                tenant_id=self._ctx.tenant_id,
                upload_id=upload_id,
                line_no=ln.line_no,
                tax_paid=ln.tax_paid,
                invoice_number=ln.invoice_number,
                invoice_date=ln.invoice_date,
                currency=kind.currency,
                invoice_value=ln.invoice_value,
                taxable_value=ln.taxable_value,
                tax_amount=ln.tax_amount,
                cess_amount=ln.cess_amount,
                port_code=ln.port_code,
                declaration_number=ln.declaration_number,
                declaration_date=ln.declaration_date,
            )
            for ln in parsed.lines
        ]
        if current is not None:
            current.updated_by = self._ctx.actor_id
        try:
            await self._uploads.store(upload, lines, superseding=current, superseded_at=clock.now())
        except TaxReturnUploadConflictError as err:
            # Another upload of the same return and period won the race: nothing of this one
            # is kept (its savepoint rolled back); the person uploads again.
            raise ConflictError(
                TAX_RETURNS["upload_conflict"], details={"code": "upload_conflict"}
            ) from err
        await self._uploads.refresh(upload)
        await self._audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=upload.id,
            summary=TAX_RETURNS["uploaded"].format(
                name=kind.name, period=period, version=upload.version, count=upload.line_count
            )[:500],
        )
        await self._events.append(
            self._ctx,
            type=UPLOADED,
            subject_type=SUBJECT,
            subject_id=upload.id,
            payload={
                "label": TAX_RETURN_EVENTS[UPLOADED],
                "upload_id": str(upload.id),
                "kind_code": upload.kind_code,
                "period": upload.period,
                "version": upload.version,
                "line_count": upload.line_count,
            },
        )
        # --- #881 pre-check blockers: the period's open refund claims of the entity re-checked
        # against the new version, in this unit of work.
        if self._claims is not None:
            start, end = _month(period)
            found = await self._uploads.open_refund_claims(
                entity_id=entity_id,
                programme_code=kind.refund_programme,
                statuses=OPEN_STATUSES,
                start=start,
                end=end,
            )
            if found:
                await self._claims.reevaluate(
                    [c.claim.id for c in found],
                    because=TAX_RETURN_BLOCKERS["rechecked"].format(name=kind.name, period=period),
                )
        # --- end #881
        return _upload_result(upload, parsed.warnings), True

    # ================================================================ reads

    async def uploads(
        self,
        *,
        kind_code: str | None,
        period: str | None,
        entity_id: uuid.UUID | None,
        include_superseded: bool,
        cursor: str | None,
        limit: int | None,
        tax_id: str | None = None,
    ) -> Page[TaxReturnUploadRead]:
        rows, next_cursor = await self._uploads.search(
            kind_code=kind_code.strip().upper() if kind_code else None,
            period=period,
            entity_id=entity_id,
            include_superseded=include_superseded,
            cursor=cursor,
            limit=limit,
            tax_id=_tax_id(tax_id),
        )
        return Page(items=[_upload_read(r) for r in rows], next_cursor=next_cursor)

    async def lines(
        self, upload_id: uuid.UUID, *, cursor: str | None, limit: int | None
    ) -> Page[TaxReturnLineRead]:
        upload = await self._uploads.get(upload_id)
        if upload is None:
            raise NotFoundError(TAX_RETURNS["upload_not_found"])
        rows, next_cursor = await self._lines.lines(upload.id, cursor=cursor, limit=limit)
        return Page(
            items=[TaxReturnLineRead.model_validate(r) for r in rows], next_cursor=next_cursor
        )

    # ================================================================ check

    async def check(
        self,
        kind_code: str,
        period: str,
        entity_id: uuid.UUID | None,
        tax_id: str | None = None,
    ) -> TaxReturnCheckRead:
        """The entity's open refund claims of the period matched to the current uploads' lines,
        recomputed now. Each claim is checked against the upload of its own exporter tax id
        (#919): the declared one on its shipping bill, else the one of the branch its invoice
        bills from, else the entity's only one; a claim of unknown tax id is matched against every
        upload. A claim whose tax id has no upload is `no_return_uploaded`. `tax_id` limits the
        check to that one."""
        code = kind_code.strip().upper()
        entity = await resolve_entity(self._entities, entity_id)
        self._require_scope(entity)
        start, end = _month(period)
        wanted = _tax_id(tax_id)
        pack = await self._entity_pack(entity)
        kind = pack.tax_return_kind(code) if pack is not None else None
        if kind is None:
            raise _error("tax_return_kind_unknown", kind_code=code)
        uploads = await self._uploads.current_for_entity_all(
            entity_id=entity, kind_code=kind.code, period=period, tax_id=wanted
        )
        if not uploads:
            return TaxReturnCheckRead(
                kind_code=kind.code,
                period=period,
                entity_id=entity,
                tax_id=wanted,
                gstin=wanted,
                upload=None,
                counts=TaxReturnCheckCounts(
                    matched=0, mismatch=0, missing_from_return=0, not_in_records=0
                ),
                rows=[],
            )
        registrations = await self._uploads.entity_registrations(entity, kind.tax_id_type)
        claims = await self._uploads.open_refund_claims(
            entity_id=entity,
            programme_code=kind.refund_programme,
            statuses=OPEN_STATUSES,
            start=start,
            end=end,
        )
        by_tax_id: dict[str, list[ClaimCandidate]] = {}
        pooled: list[ClaimCandidate] = []
        sources: dict[uuid.UUID, tuple[str | None, GstinSource]] = {}
        for open_claim in claims:
            candidate = await self._candidate(kind, open_claim)
            if candidate is None:
                continue
            gstin, source = _resolve_gstin(open_claim, candidate, registrations)
            sources[candidate.claim_id] = (gstin, source)
            if gstin is None:
                if wanted is None:
                    pooled.append(candidate)
            elif wanted is None or gstin == wanted:
                by_tax_id.setdefault(gstin, []).append(candidate)

        rows: list[TaxReturnCheckRow] = []
        by_upload = {u.tax_id: u for u in uploads}
        leftovers: list[TaxReturnLineRead] = []  # lines of no claim of their own tax id
        for upload in uploads:
            lines = [
                TaxReturnLineRead.model_validate(r) for r in await self._lines.all_lines(upload.id)
            ]
            got, _ = match(kind, by_tax_id.get(upload.tax_id, []), lines)
            for row in got:
                rows.append(row.model_copy(update=_stamp(row, sources, upload.tax_id)))
            leftovers.extend(r.line for r in got if _unclaimed(r) and r.line is not None)
        for gstin, candidates in by_tax_id.items():
            if gstin not in by_upload:
                for candidate in candidates:
                    row = no_return(candidate)
                    rows.append(row.model_copy(update=_stamp(row, sources, gstin)))
        if pooled:
            got, _ = match(kind, pooled, leftovers)
            taken = {r.line.id for r in got if r.line is not None and r.claim_id is not None}
            rows = [r for r in rows if not (_unclaimed(r) and r.line and r.line.id in taken)]
            rows.extend(
                r.model_copy(update=_stamp(r, sources, None)) for r in got if not _unclaimed(r)
            )
        rows, counts = finish(rows)
        claim_sources = {r.gstin_source for r in rows if r.claim_id is not None}
        shared = next(iter(claim_sources)) if len(claim_sources) == 1 else None
        shown = wanted or (uploads[0].tax_id if len(uploads) == 1 else None)
        return TaxReturnCheckRead(
            kind_code=kind.code,
            period=period,
            entity_id=entity,
            tax_id=shown,
            gstin=shown,
            gstin_source=shared,
            upload=_upload_read(uploads[0]),
            uploads=[_upload_read(u) for u in uploads],
            counts=counts,
            rows=rows,
        )

    async def _candidate(self, kind: TaxReturnKind, open_claim: OpenClaim) -> ClaimCandidate | None:
        """The claim with its live declaration; None when the declaration is no longer live
        (cancelled): no refund is expected for it."""
        claim, invoice = open_claim.claim, open_claim.invoice
        if claim.customs_declaration_id is None:
            return None
        bill = await self._bills.get(claim.customs_declaration_id)
        if bill is None:
            return None
        paid = bill.facts.get(kind.tax_paid_fact) if kind.tax_paid_fact else None
        amount = bill.facts.get(kind.tax_amount_fact) if kind.tax_amount_fact else None
        return ClaimCandidate(
            claim_id=claim.id,
            declaration_id=bill.id,
            shipment_id=claim.shipment_id,
            invoice_id=invoice.id if invoice is not None else None,
            declaration_number=bill.number or None,
            declaration_date=bill.filed_on,
            port_code=bill.port_code,
            tax_paid=paid if isinstance(paid, bool) else None,
            tax_amount=_decimal(amount),
            gstin=bill.gstin,
            invoice_number=invoice.ref if invoice is not None else None,
            invoice_date=invoice.issue_date if invoice is not None else None,
        )


__all__ = ["MAX_BYTES", "WORKBOOK_MAX_BYTES", "TaxReturnService"]
