"""Reviewing an onboarding import (#690, ADR 0724): a person edits, accepts, links or rejects each
proposed record. Nothing is created without this step.

Accepting creates the record through the service manual entry uses (parties and products through
the spreadsheet importers), so validation, audit and events are the same; a proposal that
duplicates an existing record is linked to it and the existing record is not written. Values read
from untrusted files are data only: a record exists only after a person with the permission that
kind needs accepts it. Bank values never reach audit entries or events (field names only).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.http import ensure_version, parse_if_match
from app.core.integration_constants import ImportField, ImportRowStatus
from app.core.numbering import DEFAULT_SERIES
from app.core.onboarding_constants import (
    BANK_KINDS,
    PARTY_EXTRA_FIELDS,
    PROPOSAL_FIELDS,
    REVIEW_STATUSES,
    SUBJECT_PROPOSAL,
    OnboardingImportStatus,
    ProposalKind,
    ProposalSource,
    ProposalStatus,
)
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.core.permissions import Permission
from app.core.tenancy import TenantContext
from app.db.session import DbSession
from app.models.onboarding_import import OnboardingImport, OnboardingProposal
from app.repositories.imports import MasterDataLookupRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.onboarding_import import OnboardingRepositories
from app.schemas.activity import NumberingSeriesWrite
from app.schemas.company import CompanyBankAccountCreate, RegistrationCreate
from app.schemas.onboarding_import import (
    FieldIssue,
    OnboardingImportEvidenceRead,
    OnboardingProposalRead,
    RecordRef,
)
from app.schemas.onboarding_review import (
    MAX_VALUE_CHARS,
    DecideError,
    DecideResult,
    DecideResults,
    ProposalAccept,
    ProposalDecision,
    ProposalEdit,
    ProposalsDecide,
)
from app.schemas.pagination import Page
from app.schemas.party import PartyUpdate
from app.services.bank_account_service import BankAccountService
from app.services.company_service import CompanyService
from app.services.document_field_service import mask
from app.services.imports.importers import PartyImporter, ProductImporter
from app.services.imports.values import RowError
from app.services.numbering_service import NumberingService
from app.services.onboarding import validation
from app.services.party_service import PartyService
from app.services.product_service import ProductService

# The permission manual entry of each kind needs (reading and editing need `master:write`).
KIND_PERMISSION: Mapping[ProposalKind, Permission] = {
    ProposalKind.PARTY: Permission.MASTER_WRITE,
    ProposalKind.PRODUCT: Permission.MASTER_WRITE,
    ProposalKind.COMPANY_REGISTRATION: Permission.SETTINGS_MANAGE,
    ProposalKind.NUMBERING_SERIES: Permission.SETTINGS_MANAGE,
    ProposalKind.COMPANY_BANK_ACCOUNT: Permission.FINANCE_WRITE,
}
# Bank values shown as `•••• 1234` to readers without `bank:reveal`.
MASKED_BANK_FIELDS = frozenset({"account_number", "iban", "routing_code", "ad_code"})
_SERIES_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")
_IMPORT_FIELDS = frozenset(f.value for f in ImportField)
_DECIDED = frozenset({ProposalStatus.CREATED, ProposalStatus.LINKED, ProposalStatus.REJECTED})
_FILES_PAGE = 200
# The record type a proposal of each kind creates or links to.
RECORD_TYPES: Mapping[ProposalKind, str] = {
    ProposalKind.PARTY: "party",
    ProposalKind.PRODUCT: "product",
    ProposalKind.COMPANY_REGISTRATION: ProposalKind.COMPANY_REGISTRATION.value,
    ProposalKind.COMPANY_BANK_ACCOUNT: ProposalKind.COMPANY_BANK_ACCOUNT.value,
    ProposalKind.NUMBERING_SERIES: ProposalKind.NUMBERING_SERIES.value,
}


@dataclass(frozen=True)
class ReviewCreators:
    """The services that create each kind of record, as manual entry builds them."""

    lookup: MasterDataLookupRepository
    parties: PartyService
    products: ProductService
    company: CompanyService
    banks: BankAccountService
    numbering: NumberingService
    series: NumberingRepository


@dataclass(frozen=True, slots=True)
class _Outcome:
    status: ProposalStatus
    record: RecordRef


@dataclass
class _Importers:
    party: PartyImporter | None = None
    product: ProductImporter | None = None
    filenames: dict[uuid.UUID, dict[uuid.UUID, str]] = field(default_factory=dict)


def effective_values(row: OnboardingProposal) -> dict[str, str]:
    """`values` with the person's `edits` applied; an empty edit clears the field."""
    out = {k: v.strip() for k, v in (row.values or {}).items() if isinstance(v, str) and v.strip()}
    for key, value in (row.edits or {}).items():
        text = (value or "").strip()
        if text:
            out[key] = text
        else:
            out.pop(key, None)
    return out


def accepted_values(row: OnboardingProposal) -> dict[str, str]:
    """The effective values a record may be created from: only the kind's proposal fields, so
    ids such as `entity_id`, `document_id` or `location_id` never come from a proposal."""
    allowed = PROPOSAL_FIELDS[ProposalKind(row.kind)]
    return {k: v for k, v in effective_values(row).items() if k in allowed}


def field_label(name: str | None) -> str:
    if name is None:
        return ""
    return copy.ONBOARDING_PROPOSAL_FIELD_LABELS.get(name) or copy.IMPORT_FIELD_LABELS.get(
        name, name
    )


def _kind_label(kind: str) -> str:
    return copy.ONBOARDING_PROPOSAL_KINDS.get(kind, kind)


def _issue(issue: validation.Issue | RowError | FieldIssue) -> FieldIssue:
    if isinstance(issue, FieldIssue):
        return issue
    name = issue.field.value if isinstance(issue.field, ImportField) else issue.field
    return FieldIssue(field=name, code=issue.code, message=issue.message)


def invalid(issues: Sequence[validation.Issue | RowError | FieldIssue]) -> UnprocessableError:
    """422 `proposal_invalid`: the fields to fix before the proposal can be accepted."""
    found = [_issue(i) for i in issues]
    messages = " ".join(i.message for i in found)
    key = "proposal_invalid_one" if len(found) == 1 else "proposal_invalid_many"
    return UnprocessableError(
        copy.ONBOARDING_REVIEW[key].format(count=len(found), messages=messages),
        details={
            "code": "proposal_invalid",
            "errors": [i.model_dump(mode="json") for i in found],
        },
    )


def _pydantic_issues(exc: ValidationError) -> list[FieldIssue]:
    out: list[FieldIssue] = []
    for e in exc.errors():
        loc = e.get("loc", ())
        name = str(loc[0]) if loc else None
        label = field_label(name) if name else ""
        if e.get("type") == "missing":
            message = copy.ONBOARDING_REVIEW["field_missing"].format(label=label)
        else:
            detail = str(e.get("msg", "")).removeprefix("Value error, ").strip()
            detail = detail if detail.endswith(".") else f"{detail}."
            message = (
                copy.ONBOARDING_REVIEW["field_invalid"].format(label=label, detail=detail)
                if label
                else detail
            )
        out.append(FieldIssue(field=name, code=str(e.get("type", "invalid")), message=message))
    return out


def _validated[M: BaseModel](model: type[M], data: Mapping[str, Any]) -> M:
    try:
        return model.model_validate(dict(data))
    except ValidationError as exc:
        raise invalid(_pydantic_issues(exc)) from None


def _error_code(exc: AppError) -> str:
    code = (exc.details or {}).get("code")
    return str(code) if code else exc.error_class.value


class OnboardingReviewService:
    def __init__(
        self,
        ctx: TenantContext,
        session: DbSession,
        repos: OnboardingRepositories,
        creators: ReviewCreators,
        *,
        permissions: frozenset[Permission],
        reveal_bank: bool,
    ) -> None:
        self._ctx = ctx
        self._session = session
        self._repos = repos
        self._creators = creators
        self._permissions = permissions
        # The access policy's bank visibility (`bank:reveal`, ADR 0145): full numbers, else masked.
        self._reveal = reveal_bank
        self._cache = _Importers()

    # ================================================================ reads

    async def list(
        self,
        onboarding_import_id: uuid.UUID,
        *,
        kind: ProposalKind | None = None,
        status: ProposalStatus | None = None,
        has_errors: bool | None = None,
        duplicates: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[OnboardingProposalRead]:
        """The batch's reviewable proposals by kind, then most seen first, then id."""
        await self._batch(onboarding_import_id)
        statuses = [s for s in REVIEW_STATUSES if status is None or s is status]
        rows: list[OnboardingProposal] = []
        if statuses:
            page_cursor: str | None = None
            while True:
                found, page_cursor = await self._repos.proposals.for_batch(
                    onboarding_import_id,
                    kinds=[kind] if kind is not None else None,
                    statuses=statuses,
                    cursor=page_cursor,
                    limit=_FILES_PAGE,
                )
                rows += found
                if page_cursor is None:
                    break
        if has_errors is not None:
            rows = [r for r in rows if bool(r.errors) is has_errors]
        if duplicates is not None:
            rows = [r for r in rows if (r.duplicate_of_id is not None) is duplicates]

        def key(r: OnboardingProposal) -> tuple[str, int, uuid.UUID]:
            return (r.kind, -r.occurrences, r.id)

        rows.sort(key=key)
        if cursor is not None:
            k, occ, rid = decode_cursor(cursor, arity=3)
            after = (str(k), int(str(occ)), uuid.UUID(str(rid)))
            rows = [r for r in rows if key(r) > after]
        size = clamp_limit(limit)
        next_cursor = None
        if len(rows) > size:
            rows = rows[:size]
            last = key(rows[-1])
            next_cursor = encode_cursor((last[0], last[1], last[2]))
        names = await self._filenames(onboarding_import_id)
        labels = await self._labels(rows)
        return Page(items=[self._read(r, names, labels) for r in rows], next_cursor=next_cursor)

    async def get(
        self, onboarding_import_id: uuid.UUID, proposal_id: uuid.UUID
    ) -> OnboardingProposalRead:
        await self._batch(onboarding_import_id)
        row = await self._proposal(onboarding_import_id, proposal_id, lock=False)
        return await self._read_one(row, onboarding_import_id)

    # ================================================================ edit

    async def edit(
        self,
        onboarding_import_id: uuid.UUID,
        proposal_id: uuid.UUID,
        data: ProposalEdit,
        *,
        if_match: str | None,
    ) -> OnboardingProposalRead:
        batch = await self._batch(onboarding_import_id)
        row = await self._proposal(onboarding_import_id, proposal_id, lock=True)
        self._ensure_open(batch, row)
        ensure_version(parse_if_match(if_match), row.version)
        kind = ProposalKind(row.kind)
        allowed = PROPOSAL_FIELDS[kind]
        for name, value in data.values.items():
            if name not in allowed:
                raise UnprocessableError(
                    copy.ONBOARDING_REVIEW["field_unknown"].format(
                        field=name, kind=_kind_label(kind)
                    ),
                    details={"code": "field_unknown", "field": name},
                )
            if value is not None and len(value) > MAX_VALUE_CHARS:
                raise UnprocessableError(
                    copy.ONBOARDING_REVIEW["value_too_long"].format(
                        field=field_label(name), limit=MAX_VALUE_CHARS
                    ),
                    details={"code": "value_too_long", "field": name},
                )
        # A new dict, so the change is seen (and re-encrypted for bank rows).
        row.edits = {
            **(row.edits or {}),
            **{name: (value or "").strip() for name, value in data.values.items()},
        }
        await self._revalidate(batch, row)
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._repos.proposals.flush()
        await self._repos.proposals.refresh(row)
        fields = sorted(data.values)
        await self._repos.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            summary=copy.ONBOARDING_REVIEW["audit.edited"].format(
                kind=_kind_label(kind), fields=", ".join(field_label(f) for f in fields)
            ),
            changes={f: {"changed": True} for f in fields},
        )
        await self._repos.events.append(
            self._ctx,
            type="onboarding_proposal.edited",
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            payload={"fields": fields},
        )
        return await self._read_one(row, onboarding_import_id)

    # ================================================================ decisions

    async def accept(
        self,
        onboarding_import_id: uuid.UUID,
        proposal_id: uuid.UUID,
        data: ProposalAccept,
        *,
        if_match: str | None,
    ) -> OnboardingProposalRead:
        batch = await self._batch(onboarding_import_id)
        row = await self._proposal(onboarding_import_id, proposal_id, lock=True)
        self._ensure_open(batch, row)
        self._ensure_kind(row)
        ensure_version(parse_if_match(if_match), row.version)
        outcome = await self._accept(batch.home_country, row, as_new=data.as_new)
        return await self._read_one(row, onboarding_import_id, outcome.record)

    async def reject(
        self, onboarding_import_id: uuid.UUID, proposal_id: uuid.UUID, *, if_match: str | None
    ) -> OnboardingProposalRead:
        batch = await self._batch(onboarding_import_id)
        row = await self._proposal(onboarding_import_id, proposal_id, lock=True)
        self._ensure_open(batch, row)
        ensure_version(parse_if_match(if_match), row.version)
        await self._reject(row)
        return await self._read_one(row, onboarding_import_id)

    async def decide(self, onboarding_import_id: uuid.UUID, data: ProposalsDecide) -> DecideResults:
        """The decision for each id in its own savepoint: one refused proposal doesn't undo the
        others. Results are in request order."""
        batch = await self._batch(onboarding_import_id)
        if batch.status == OnboardingImportStatus.CLOSED:
            raise self._closed()
        home_country = batch.home_country
        results: list[DecideResult] = []
        for proposal_id in data.ids:
            before: ProposalStatus | None = None
            try:
                async with self._session.begin_nested():
                    row = await self._proposal(onboarding_import_id, proposal_id, lock=True)
                    before = ProposalStatus(row.status)
                    self._ensure_undecided(row)
                    if data.decision is ProposalDecision.ACCEPT:
                        self._ensure_kind(row)
                        if row.source == ProposalSource.AI:
                            raise ConflictError(
                                "Review and accept this AI suggestion individually.",
                                details={"code": "individual_review_required"},
                            )
                        outcome = await self._accept(home_country, row, as_new=data.as_new)
                        after = outcome.status
                    else:
                        await self._reject(row)
                        after = ProposalStatus.REJECTED
                results.append(DecideResult(id=proposal_id, status=after))
            except AppError as exc:
                # The savepoint undid whatever this proposal wrote; cached lookups may name a
                # record that no longer exists, so they are read again.
                self._cache = _Importers()
                results.append(
                    DecideResult(
                        id=proposal_id,
                        status=before,
                        error=DecideError(code=_error_code(exc), message=exc.safe_message),
                    )
                )
        return DecideResults(results=results)

    async def _accept(
        self, home_country: str, row: OnboardingProposal, *, as_new: bool
    ) -> _Outcome:
        result = await self._revalidate_home(home_country, row)
        if result.errors:
            raise invalid(result.errors)
        kind = ProposalKind(row.kind)
        if row.duplicate_of_id is not None and row.duplicate_of_type and not as_new:
            outcome = _Outcome(
                ProposalStatus.LINKED,
                await self._live_record(kind, row.duplicate_of_type, row.duplicate_of_id),
            )
        else:
            outcome = await self._create(kind, accepted_values(row), as_new=as_new)
        await self._decided(row, outcome.status, outcome.record)
        summary_key = (
            "audit.accepted" if outcome.status is ProposalStatus.CREATED else "audit.linked"
        )
        await self._repos.audit.record(
            self._ctx,
            action=AuditAction.APPROVE,
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            summary=copy.ONBOARDING_REVIEW[summary_key].format(kind=_kind_label(kind)),
            changes=changes_between(
                {"status": ProposalStatus.PROPOSED.value}, {"status": outcome.status.value}
            ),
        )
        payload: dict[str, Any] = {
            "kind": kind.value,
            "record_type": outcome.record.type,
            "record_id": str(outcome.record.id),
        }
        if outcome.status is ProposalStatus.CREATED:
            payload["as_new"] = as_new
        await self._repos.events.append(
            self._ctx,
            type=(
                "onboarding_proposal.accepted"
                if outcome.status is ProposalStatus.CREATED
                else "onboarding_proposal.linked"
            ),
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            payload=payload,
        )
        return outcome

    async def _reject(self, row: OnboardingProposal) -> None:
        await self._decided(row, ProposalStatus.REJECTED, None)
        await self._repos.audit.record(
            self._ctx,
            action=AuditAction.REJECT,
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            summary=copy.ONBOARDING_REVIEW["audit.rejected"].format(kind=_kind_label(row.kind)),
            changes=changes_between(
                {"status": ProposalStatus.PROPOSED.value}, {"status": ProposalStatus.REJECTED.value}
            ),
        )
        await self._repos.events.append(
            self._ctx,
            type="onboarding_proposal.rejected",
            subject_type=SUBJECT_PROPOSAL,
            subject_id=row.id,
            payload={"kind": row.kind},
        )

    async def _decided(
        self, row: OnboardingProposal, status: ProposalStatus, record: RecordRef | None
    ) -> None:
        row.status = status.value
        row.edited_fields = sorted(row.edits or {})
        row.decided_by = self._ctx.actor_id
        row.decided_at = clock.now()
        if record is not None:
            row.created_record_type = record.type
            row.created_record_id = record.id
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._repos.proposals.flush()
        await self._repos.proposals.refresh(row)

    # ================================================================ creating records

    async def _create(
        self, kind: ProposalKind, values: dict[str, str], *, as_new: bool
    ) -> _Outcome:
        match kind:
            case ProposalKind.PARTY:
                return await self._create_party(values, as_new=as_new)
            case ProposalKind.PRODUCT:
                return await self._create_product(values, as_new=as_new)
            case ProposalKind.COMPANY_REGISTRATION:
                return await self._create_registration(values)
            case ProposalKind.COMPANY_BANK_ACCOUNT:
                return await self._create_bank_account(values)
            case ProposalKind.NUMBERING_SERIES:
                return await self._create_series(values)

    @staticmethod
    def _import_values(values: Mapping[str, str]) -> dict[ImportField, str]:
        return {
            ImportField(k): v
            for k, v in values.items()
            if k in _IMPORT_FIELDS and k not in PARTY_EXTRA_FIELDS
        }

    async def _party_importer(self) -> PartyImporter:
        if self._cache.party is None:
            importer = PartyImporter(self._creators.lookup, self._creators.parties)
            await importer.load()
            self._cache.party = importer
        return self._cache.party

    async def _product_importer(self) -> ProductImporter:
        if self._cache.product is None:
            importer = ProductImporter(self._creators.lookup, self._creators.products)
            await importer.load()
            self._cache.product = importer
        return self._cache.product

    async def _create_party(self, values: dict[str, str], *, as_new: bool) -> _Outcome:
        # Checked before anything is created: an invalid Incoterm creates nothing.
        extras: dict[str, str] = {k: values[k] for k in PARTY_EXTRA_FIELDS if k in values}
        update = _validated(PartyUpdate, extras) if extras else None
        importer = await self._party_importer()
        import_values = self._import_values(values)
        if as_new:
            checked = importer.check(import_values)
            errors = importer.errors(checked)
            if errors:
                raise invalid(errors)
            party_id = await importer.create(checked)
            # The importer's dedupe list doesn't know this party: read it again next time.
            self._cache.party = None
        else:
            decision = await importer.commit(import_values, 1)
            if decision.status is ImportRowStatus.INVALID:
                raise invalid(decision.errors)
            assert decision.entity_id is not None
            if decision.status is ImportRowStatus.DUPLICATE:
                return _Outcome(
                    ProposalStatus.LINKED, RecordRef(type="party", id=decision.entity_id)
                )
            party_id = decision.entity_id
        if update is not None:
            party = await self._creators.parties.get(party_id)
            await self._creators.parties.update(party_id, update, expected_version=party.version)
        return _Outcome(
            ProposalStatus.CREATED,
            RecordRef(type="party", id=party_id, label=values.get(ImportField.LEGAL_NAME.value)),
        )

    async def _create_product(self, values: dict[str, str], *, as_new: bool) -> _Outcome:
        importer = await self._product_importer()
        import_values = self._import_values(values)
        if as_new:
            checked = importer.check(import_values)
            errors = importer.errors(checked)
            if errors:
                raise invalid(errors)
            product_id = await importer.create(checked)
            self._cache.product = None
        else:
            decision = await importer.commit(import_values, 1)
            if decision.status is ImportRowStatus.INVALID:
                raise invalid(decision.errors)
            assert decision.entity_id is not None
            if decision.status is ImportRowStatus.DUPLICATE:
                return _Outcome(
                    ProposalStatus.LINKED, RecordRef(type="product", id=decision.entity_id)
                )
            product_id = decision.entity_id
        return _Outcome(
            ProposalStatus.CREATED,
            RecordRef(type="product", id=product_id, label=values.get(ImportField.NAME.value)),
        )

    async def _create_registration(self, values: dict[str, str]) -> _Outcome:
        data = _validated(RegistrationCreate, values)
        reg = await self._creators.company.create_registration(data)
        return _Outcome(
            ProposalStatus.CREATED,
            RecordRef(
                type=ProposalKind.COMPANY_REGISTRATION.value,
                id=reg.id,
                label=f"{reg.type_code} {reg.number}",
            ),
        )

    async def _create_bank_account(self, values: dict[str, str]) -> _Outcome:
        data: dict[str, Any] = dict(values)
        # Never the default from an import, not even the first account of its currency (an
        # uploaded file must not choose the account printed on documents); a person sets it.
        data["is_default"] = False
        account = await self._creators.banks.create_company(
            _validated(CompanyBankAccountCreate, data), auto_default=False
        )
        return _Outcome(
            ProposalStatus.CREATED,
            RecordRef(
                type=ProposalKind.COMPANY_BANK_ACCOUNT.value, id=account.id, label=account.label
            ),
        )

    async def _create_series(self, values: dict[str, str]) -> _Outcome:
        key = values.get("key", "")
        if key not in DEFAULT_SERIES or not set(key) <= _SERIES_KEY_CHARS:
            issue = (
                FieldIssue(
                    field="key",
                    code="missing",
                    message=copy.ONBOARDING_REVIEW["field_missing"].format(
                        label=field_label("key")
                    ),
                )
                if not key
                else FieldIssue(
                    field="key",
                    code="series_unknown",
                    message=copy.ONBOARDING_REVIEW["series_unknown"].format(value=key),
                )
            )
            raise invalid([issue])
        existing = await self._creators.series.get_by_key(key)
        data: dict[str, Any] = {
            k: values[k] for k in ("template", "reset", "next_value") if k in values
        }
        if "reset" not in data:
            # Keep how the series restarts today (or its default) unless the proposal says.
            data["reset"] = existing.reset if existing is not None else DEFAULT_SERIES[key][1].value
        write = _validated(NumberingSeriesWrite, data)
        await self._creators.numbering.upsert(key, write, expected_version=None)
        series = await self._creators.series.get_by_key(key)
        assert series is not None
        return _Outcome(
            ProposalStatus.CREATED,
            RecordRef(type=ProposalKind.NUMBERING_SERIES.value, id=series.id, label=key),
        )

    # ================================================================ helpers

    async def _live_record(
        self, kind: ProposalKind, record_type: str, record_id: uuid.UUID
    ) -> RecordRef:
        """The existing record a duplicate links to: it must exist in this workspace (RLS), be
        live and be of the proposal's kind; otherwise 422 `duplicate_not_found`."""
        label: str | None = None
        live = False
        if record_type == RECORD_TYPES[kind]:
            try:
                match kind:
                    case ProposalKind.PARTY:
                        party = await self._creators.parties.get(record_id)
                        live, label = party.archived_at is None, party.legal_name
                    case ProposalKind.PRODUCT:
                        product = await self._creators.products.get(record_id)
                        live, label = product.archived_at is None, product.name
                    case ProposalKind.COMPANY_REGISTRATION:
                        reg = await self._creators.company.get_registration(record_id)
                        live, label = reg.archived_at is None, f"{reg.type_code} {reg.number}"
                    case ProposalKind.COMPANY_BANK_ACCOUNT:
                        # Archived accounts are not found here.
                        account = await self._creators.banks.get_company(record_id)
                        live, label = True, account.label
                    case ProposalKind.NUMBERING_SERIES:
                        series = await self._creators.series.get(record_id)
                        live = series is not None and series.entity_id is None
                        label = series.key if series is not None else None
            except NotFoundError:
                live = False
        if not live:
            raise UnprocessableError(
                copy.ONBOARDING_REVIEW["duplicate_not_found"],
                details={"code": "duplicate_not_found"},
            )
        return RecordRef(type=record_type, id=record_id, label=label)

    async def _batch(self, onboarding_import_id: uuid.UUID) -> OnboardingImport:
        batch = await self._repos.imports.get(onboarding_import_id)
        if batch is None:
            raise NotFoundError(
                copy.ONBOARDING_IMPORT["not_found"],
                details={"code": "onboarding_import_not_found"},
            )
        return batch

    async def _proposal(
        self, onboarding_import_id: uuid.UUID, proposal_id: uuid.UUID, *, lock: bool
    ) -> OnboardingProposal:
        repo = self._repos.proposals
        row = await (repo.get_locked(proposal_id) if lock else repo.get(proposal_id))
        if (
            row is None
            or row.onboarding_import_id != onboarding_import_id
            or row.status not in {s.value for s in REVIEW_STATUSES}
        ):
            raise NotFoundError(
                copy.ONBOARDING_REVIEW["proposal_not_found"],
                details={"code": "proposal_not_found"},
            )
        return row

    @staticmethod
    def _closed() -> ConflictError:
        return ConflictError(
            copy.ONBOARDING_REVIEW["closed"], details={"code": "onboarding_import_closed"}
        )

    def _ensure_open(self, batch: OnboardingImport, row: OnboardingProposal) -> None:
        """Status before version: a closed import or a decided proposal is a 409 even with an
        old `If-Match`."""
        if batch.status == OnboardingImportStatus.CLOSED:
            raise self._closed()
        self._ensure_undecided(row)

    @staticmethod
    def _ensure_undecided(row: OnboardingProposal) -> None:
        if row.status in _DECIDED:
            raise ConflictError(
                copy.ONBOARDING_REVIEW["proposal_decided"].format(
                    status=copy.ONBOARDING_REVIEW[f"status.{row.status}"]
                ),
                details={"code": "proposal_decided", "status": row.status},
            )

    def _ensure_kind(self, row: OnboardingProposal) -> None:
        needed = KIND_PERMISSION[ProposalKind(row.kind)]
        if needed not in self._permissions:
            raise PermissionDeniedError(
                copy.ONBOARDING_REVIEW["kind_forbidden"].format(
                    kind=copy.ONBOARDING_PROPOSAL_KINDS[row.kind]
                ),
                details={"code": "kind_forbidden", "kind": row.kind, "permission": needed.value},
            )

    async def _revalidate(self, batch: OnboardingImport, row: OnboardingProposal) -> None:
        await self._revalidate_home(batch.home_country, row)

    async def _revalidate_home(
        self, home_country: str, row: OnboardingProposal
    ) -> validation.Validation:
        """Runs the shared checks (ADR 0724) and stores what they say on the proposal. A
        duplicate the checks no longer report is kept (consolidation found it)."""
        found = await validation.validate_proposals(
            self._ctx, self._session, home_country=home_country, proposals=[row]
        )
        result = found.get(row.id, validation.Validation())
        row.errors = [_issue(i).model_dump(mode="json") for i in result.errors]
        row.warnings = [_issue(i).model_dump(mode="json") for i in result.warnings]
        if result.duplicate_of is not None:
            row.duplicate_of_type, row.duplicate_of_id = result.duplicate_of
            row.duplicate_reason = (result.duplicate_reason or "")[:200] or None
        return result

    async def _filenames(self, onboarding_import_id: uuid.UUID) -> dict[uuid.UUID, str]:
        cached = self._cache.filenames.get(onboarding_import_id)
        if cached is not None:
            return cached
        names: dict[uuid.UUID, str] = {}
        cursor: str | None = None
        while True:
            files, cursor = await self._repos.files.for_batch(
                onboarding_import_id, cursor=cursor, limit=_FILES_PAGE
            )
            names.update({f.id: f.filename for f in files})
            if cursor is None:
                break
        self._cache.filenames[onboarding_import_id] = names
        return names

    async def _labels(self, rows: Sequence[OnboardingProposal]) -> dict[tuple[str, uuid.UUID], str]:
        """The display names of the records these proposals duplicate or created, in one query
        for the whole page (#1044). A record gone or in another workspace has no label."""
        refs: set[tuple[str, uuid.UUID]] = set()
        for row in rows:
            if row.duplicate_of_id is not None and row.duplicate_of_type:
                refs.add((row.duplicate_of_type, row.duplicate_of_id))
            if row.created_record_id is not None and row.created_record_type:
                refs.add((row.created_record_type, row.created_record_id))
        if not refs:
            return {}
        return await self._repos.proposals.record_labels(refs)

    async def _read_one(
        self,
        row: OnboardingProposal,
        onboarding_import_id: uuid.UUID,
        record: RecordRef | None = None,
    ) -> OnboardingProposalRead:
        filenames = await self._filenames(onboarding_import_id)
        return self._read(row, filenames, await self._labels([row]), record)

    def _read(
        self,
        row: OnboardingProposal,
        filenames: Mapping[uuid.UUID, str],
        labels: Mapping[tuple[str, uuid.UUID], str],
        record: RecordRef | None = None,
    ) -> OnboardingProposalRead:
        bank = ProposalKind(row.kind) in BANK_KINDS and not self._reveal
        values = effective_values(row)
        if bank:
            values = {
                k: (mask(v) or "") if k in MASKED_BANK_FIELDS else v for k, v in values.items()
            }
        evidence: list[OnboardingImportEvidenceRead] = []
        for item in row.evidence or []:
            file_id = _uuid(item.get("file_id"))
            quote = str(item.get("quote") or "")
            evidence.append(
                OnboardingImportEvidenceRead(
                    file_id=file_id,
                    filename=filenames.get(file_id) if file_id is not None else None,
                    page=item.get("page") if isinstance(item.get("page"), int) else None,
                    field=str(item.get("field") or ""),
                    quote=(mask(quote) or "") if bank else quote,
                )
            )
        decided = row.status in _DECIDED
        created = None
        if row.created_record_id is not None and row.created_record_type:
            created = (
                record
                if record is not None and record.id == row.created_record_id
                else RecordRef(
                    type=row.created_record_type,
                    id=row.created_record_id,
                    label=labels.get((row.created_record_type, row.created_record_id)),
                )
            )
        return OnboardingProposalRead(
            id=row.id,
            onboarding_import_id=row.onboarding_import_id,
            kind=ProposalKind(row.kind),
            status=ProposalStatus(row.status),
            source=row.source,
            values=values,
            edited_fields=list(row.edited_fields) if decided else sorted(row.edits or {}),
            confidence=float(row.confidence) if row.confidence is not None else None,
            field_confidence=dict(row.field_confidence or {}),
            evidence=evidence,
            occurrences=row.occurrences,
            errors=[FieldIssue.model_validate(e) for e in row.errors or []],
            warnings=[FieldIssue.model_validate(w) for w in row.warnings or []],
            duplicate_of=(
                RecordRef(
                    type=row.duplicate_of_type,
                    id=row.duplicate_of_id,
                    label=labels.get((row.duplicate_of_type, row.duplicate_of_id)),
                )
                if row.duplicate_of_id is not None and row.duplicate_of_type
                else None
            ),
            duplicate_reason=row.duplicate_reason,
            created_record=created,
            decided_by=row.decided_by,
            decided_at=row.decided_at,
            version=row.version,
            updated_at=row.updated_at,
        )


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None
