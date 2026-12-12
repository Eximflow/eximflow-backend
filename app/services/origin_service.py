"""Origin worksheets (ORG-01, ADR 0287): fill a product's bill of materials against a trade
agreement's product-specific rule, get pass or fail with the reasons, confirm a pass as evidence.

- Every create and update recomputes the result with the pure engine (`app.rules.origin.engine`)
  and stores it with the worksheet.
- Inputs must be in the price currency (422 `origin_input_currency_mismatch`); an unknown
  agreement is 422 `origin_agreement_unknown`.
- Confirming (`trade:write`) locks a passing worksheet. The result is recomputed against today's
  agreement data first, so what gets confirmed is what the rules say now. Editing a confirmed
  worksheet archives it and creates the next revision (`supersedes_id`, `revision_no + 1`).
- The agreement's accepted price bases, the trading pair (`exporting_country`,
  `importing_country`: parties of the agreement) and per-party entry into force are checked before
  the engine runs (#739); the exporter defaults to the workspace's country when it is a party.
- Refusals that depend on the record's state (archived, already confirmed, not passing) answer
  before the `If-Match` version is compared.

Events carry codes and ids, never amounts (the activity feed is workspace-wide); audit entries
carry the field changes.
"""

from __future__ import annotations

import builtins
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.ids import new_id
from app.core.permissions import Permission
from app.core.tenancy import TenantContext
from app.models.origin import OriginWorksheet
from app.models.product import Product
from app.models.tenant import Tenant
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.identity import TenantRepository
from app.repositories.origin import OriginWorksheetRepository
from app.rules.origin.engine import (
    NoRuleError,
    PriceBasisNotAcceptedError,
    evaluate,
    plain,
)
from app.rules.origin.hs_editions import HsEditionChangedError, check_edition
from app.rules.origin.loader import AgreementCatalog
from app.rules.origin.model import (
    Agreement,
    MaterialInput,
    OriginResult,
    OriginStatus,
    PriceBasis,
    expand,
)
from app.schemas.origin import (
    OriginAgreementRead,
    OriginInput,
    OriginInputRead,
    OriginWorksheetCreate,
    OriginWorksheetRead,
    OriginWorksheetUpdate,
)
from app.schemas.pagination import Page
from app.services.payments.money import fits_minor_unit
from app.services.payments_support import tenant_today
from app.services.record_support import ensure_can_see_archived
from app.validators.iso import validate_currency

SUBJECT = "origin_worksheet"
_HS = re.compile(r"^\d{6,12}$")
# Fields the audit trail compares.
_AUDITED = (
    "agreement_code",
    "hs_code",
    "price_basis",
    "price_amount",
    "price_currency",
    "inputs",
    "valid_from",
    "valid_to",
    "exporting_country",
    "importing_country",
    "result_status",
)
_TRADING_FIELDS = ("exporting_country", "importing_country")


def _unprocessable(error: str, **params: Any) -> UnprocessableError:
    details: dict[str, Any] = {"code": error}
    details.update(
        {
            k: v
            for k, v in params.items()
            if k in ("index", "agreement_code", "field", "country", "pair")
        }
    )
    if "index" in params:
        # People count inputs from 1; `details.index` stays 0-based for clients.
        params = {**params, "number": params["index"] + 1}
    return UnprocessableError(copy.ORIGIN[error].format(**params), details=details)


def _basis_refused(agreement: Agreement) -> UnprocessableError:
    return _unprocessable(
        "origin_price_basis_not_accepted",
        agreement=agreement.name,
        accepted=" or ".join(b.value for b in agreement.price_bases),
        agreement_code=agreement.code,
    )


def _conflict(code: str) -> ConflictError:
    return ConflictError(copy.ORIGIN[code], details={"code": code})


def _archived() -> ConflictError:
    return ConflictError(copy.RECORDS["subject_archived"], details={"code": "subject_archived"})


def _digits(raw: str | None) -> str | None:
    if raw is None:
        return None
    digits = re.sub(r"[\s.\-]", "", raw)
    return digits if _HS.fullmatch(digits) else None


def _product_hs(product: Product, agreement: Agreement | None) -> str | None:
    """The product's HS code for the rule lookup.

    Digits after the sixth belong to `hs_country`'s national tariff schedule. They are kept only
    when that country is a party of the agreement; otherwise only the international HS6 is used.
    """
    digits = _digits(product.hs_code)
    if digits is None or agreement is None:
        return digits
    if product.hs_country and product.hs_country.upper() in expand(agreement.parties):
        return digits
    return digits[:6]


def _amount(value: Decimal) -> str:
    # 12.5000 from the database and 12.50 from a request are one amount.
    return plain(value)


@dataclass(frozen=True)
class _Draft:
    """What a worksheet says before the engine checks it."""

    agreement_code: str
    hs_code: str
    price_basis: PriceBasis
    price_amount: Decimal
    price_currency: str
    inputs: list[dict[str, Any]] = field(default_factory=list)
    valid_from: date | None = None
    valid_to: date | None = None
    exporting_country: str | None = None
    importing_country: str | None = None

    @staticmethod
    def of(row: OriginWorksheet) -> _Draft:
        return _Draft(
            agreement_code=row.agreement_code,
            hs_code=row.hs_code,
            price_basis=PriceBasis(row.price_basis),
            price_amount=row.price_amount,
            price_currency=row.price_currency,
            inputs=[dict(i) for i in row.inputs],
            valid_from=row.valid_from,
            valid_to=row.valid_to,
            exporting_country=row.exporting_country,
            importing_country=row.importing_country,
        )

    def snapshot(self, status: str | None) -> dict[str, Any]:
        return {
            "agreement_code": self.agreement_code,
            "hs_code": self.hs_code,
            "price_basis": self.price_basis.value,
            "price_amount": _amount(self.price_amount),
            "price_currency": self.price_currency,
            "inputs": self.inputs,
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "exporting_country": self.exporting_country,
            "importing_country": self.importing_country,
            "result_status": status,
        }


def _stored_input(item: OriginInput, currency: str) -> dict[str, Any]:
    return {
        "description": item.description,
        "hs_code": item.hs_code,
        "origin": item.origin,
        "value": _amount(item.value),
        "currency": item.currency or currency,
        "supplier_party_id": str(item.supplier_party_id) if item.supplier_party_id else None,
        "evidence_document_id": (
            str(item.evidence_document_id) if item.evidence_document_id else None
        ),
    }


@dataclass(frozen=True)
class OriginRepositories:
    worksheets: OriginWorksheetRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository


class OriginWorksheetService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: OriginRepositories,
        agreements: AgreementCatalog,
        *,
        permissions: frozenset[Permission],
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._agreements = agreements
        self._permissions = permissions
        self._tenant_row: Tenant | None = None

    async def _tenant(self) -> Tenant | None:
        if self._tenant_row is None:
            self._tenant_row = await self._r.tenants.get(self._ctx.tenant_id)
        return self._tenant_row

    # ================================================================ agreements

    def list_agreements(self) -> builtins.list[OriginAgreementRead]:
        return [
            OriginAgreementRead(
                code=a.code,
                name=a.name,
                parties=a.parties,
                party_countries=sorted(expand(a.parties)),
                cumulation=a.cumulation,
                effective_from=a.effective_from,
                de_minimis_pct=plain(a.de_minimis_pct),
                rvc_method=a.rvc_method,
                status=a.status,
                price_bases=list(a.price_bases),
                fob_rvc_uplift_pct=plain(a.fob_rvc_uplift_pct),
                party_entry_into_force=dict(a.party_entry_into_force),
                pair_entry_into_force=dict(a.pair_entry_into_force),
                hs_edition=a.hs_edition,
                de_minimis_excluded_chapters=list(a.de_minimis_excluded_chapters),
            )
            for a in self._agreements.all()
        ]

    # ================================================================ checks

    async def _product(self, product_id: uuid.UUID, *, live: bool) -> Product:
        product = await self._r.worksheets.product(product_id)
        if product is None:
            raise NotFoundError(copy.ORIGIN["product_not_found"])
        if live and product.archived_at is not None:
            raise ConflictError(
                copy.ORIGIN["product_archived"], details={"code": "subject_archived"}
            )
        return product

    def _agreement(self, code: str) -> Agreement:
        agreement = self._agreements.get(code)
        if agreement is None:
            raise _unprocessable("origin_agreement_unknown", code=code, agreement_code=code)
        return agreement

    async def _compute(self, draft: _Draft) -> OriginResult:
        """Validate the draft in a fixed order and run the engine."""
        agreement = self._agreement(draft.agreement_code)
        currency = draft.price_currency
        if not validate_currency(currency).ok:
            raise _unprocessable("origin_currency_invalid", currency=currency)
        if not fits_minor_unit(draft.price_amount, currency):
            raise _unprocessable("origin_amount_precision", currency=currency)
        for index, item in enumerate(draft.inputs):
            if item["currency"] != currency:
                raise _unprocessable(
                    "origin_input_currency_mismatch", currency=currency, index=index
                )
            if not fits_minor_unit(Decimal(item["value"]), currency):
                raise _unprocessable("origin_amount_precision", currency=currency, index=index)
        assert draft.valid_from is not None
        if draft.valid_to is not None and draft.valid_to < draft.valid_from:
            raise _unprocessable("origin_validity_order")
        self._check_trade(agreement, draft)
        await self._check_links(draft.inputs)
        inputs = [
            MaterialInput(hs_code=i["hs_code"], origin=i["origin"], value=Decimal(i["value"]))
            for i in draft.inputs
        ]
        try:
            check_edition(agreement, hs_code=draft.hs_code, inputs=inputs)
        except HsEditionChangedError as exc:
            raise _unprocessable(
                "origin_hs_edition_changed",
                hs_code=exc.hs_code,
                edition=f"HS {exc.edition.value[2:]}",
                agreement=agreement.name,
                agreement_code=agreement.code,
                **({} if exc.index is None else {"index": exc.index}),
            ) from exc
        try:
            return evaluate(
                agreement,
                hs_code=draft.hs_code,
                price=draft.price_amount,
                inputs=inputs,
                price_basis=draft.price_basis,
            )
        except PriceBasisNotAcceptedError as exc:
            raise _basis_refused(agreement) from exc
        except NoRuleError as exc:
            raise _unprocessable(
                "origin_rule_not_found",
                agreement=agreement.name,
                hs_code=exc.hs_code,
                agreement_code=agreement.code,
            ) from exc

    @staticmethod
    def _check_trade(agreement: Agreement, draft: _Draft) -> None:
        """Price basis, trading pair and entry into force, in this order (#739)."""
        assert draft.valid_from is not None
        if draft.price_basis not in agreement.price_bases:
            raise _basis_refused(agreement)
        parties = expand(agreement.parties)
        pair = {name: getattr(draft, name) for name in _TRADING_FIELDS}
        for name, country in pair.items():
            if country is not None and country not in parties:
                raise _unprocessable(
                    "origin_country_not_party",
                    # Not `country`: details name the field only (`country` is for not-in-force).
                    given=country,
                    agreement=agreement.name,
                    field=name,
                    agreement_code=agreement.code,
                )
        if agreement.party_entry_into_force or agreement.pair_entry_into_force:
            for name, country in pair.items():
                if country is None:
                    raise _unprocessable(
                        "origin_trading_parties_required",
                        agreement=agreement.name,
                        field=name,
                        agreement_code=agreement.code,
                    )
        start = agreement.effective_from
        exporter, importer = pair["exporting_country"], pair["importing_country"]
        listed, pair_since = (
            agreement.pair_in_force_from(exporter, importer)
            if exporter is not None and importer is not None
            else (False, None)
        )
        if listed:
            # The pair's own date decides (#941); the two parties' own dates aren't consulted.
            if pair_since is None:
                raise _unprocessable(
                    "origin_pair_not_in_force",
                    agreement=agreement.name,
                    exporter=exporter,
                    importer=importer,
                    pair=agreement.pair_key(exporter, importer),
                    agreement_code=agreement.code,
                )
            start = max(start, pair_since)
        else:
            for country in pair.values():
                if country is None:
                    continue
                since = agreement.in_force_from(country)
                if since is None:
                    raise _unprocessable(
                        "origin_party_not_in_force",
                        agreement=agreement.name,
                        country=country,
                        agreement_code=agreement.code,
                    )
                start = max(start, since)
        if draft.valid_from < start:
            raise _unprocessable(
                "origin_agreement_not_in_force",
                agreement=agreement.name,
                date=start.isoformat(),
                agreement_code=agreement.code,
            )

    async def _check_links(self, inputs: Sequence[dict[str, Any]]) -> None:
        """Suppliers and evidence documents must be live records of this workspace."""
        suppliers = {
            i: uuid.UUID(x["supplier_party_id"])
            for i, x in enumerate(inputs)
            if x.get("supplier_party_id")
        }
        documents = {
            i: uuid.UUID(x["evidence_document_id"])
            for i, x in enumerate(inputs)
            if x.get("evidence_document_id")
        }
        found = await self._r.worksheets.live_party_ids(set(suppliers.values()))
        for index, party_id in suppliers.items():
            if party_id not in found:
                raise _unprocessable("origin_supplier_not_found", index=index)
        found = await self._r.worksheets.live_document_ids(set(documents.values()))
        for index, document_id in documents.items():
            if document_id not in found:
                raise _unprocessable("origin_evidence_not_found", index=index)

    # ================================================================ writes

    async def create(
        self, product_id: uuid.UUID, data: OriginWorksheetCreate
    ) -> OriginWorksheetRead:
        product = await self._product(product_id, live=True)
        agreement = self._agreements.get(data.agreement_code)
        hs_code = data.hs_code or _product_hs(product, agreement)
        if hs_code is None:
            raise _unprocessable("origin_hs_code_required")
        exporting = data.exporting_country
        if "exporting_country" not in data.model_fields_set and agreement is not None:
            # The workspace's own country when it is a party; an unknown agreement fails later.
            tenant = await self._tenant()
            home = tenant.country.upper() if tenant and tenant.country else None
            if home in expand(agreement.parties):
                exporting = home
        draft = _Draft(
            agreement_code=data.agreement_code,
            hs_code=hs_code,
            price_basis=data.price_basis,
            price_amount=data.price_amount,
            price_currency=data.price_currency,
            inputs=[_stored_input(i, data.price_currency) for i in data.inputs],
            valid_from=data.valid_from or tenant_today(await self._tenant()),
            valid_to=data.valid_to,
            exporting_country=exporting,
            importing_country=data.importing_country,
        )
        result = await self._compute(draft)
        row = await self._insert(product.id, draft, result, supersedes=None, revision_no=1)
        await self._audit_created(row, draft)
        await self._event(row, "origin_worksheet.created")
        return await self._fresh(row)

    async def update(
        self, worksheet_id: uuid.UUID, data: OriginWorksheetUpdate, *, expected_version: int
    ) -> OriginWorksheetRead:
        row = await self._writable(worksheet_id)
        ensure_version(expected_version, row.version)
        before = _Draft.of(row)
        draft = self._apply(before, data)
        result = await self._compute(draft)
        changes = changes_between(
            before.snapshot(row.result_status), draft.snapshot(result.status.value)
        )
        stored = result.model_dump(mode="json")
        if not changes and stored == row.result:
            # Nothing changed: a confirmed worksheet stays confirmed and locked.
            return await self._fresh(row)
        if row.confirmed_at is not None:
            return await self._supersede(row, draft, result)
        self._fill(row, draft, result)
        self._touch(row)
        await self._r.worksheets.flush()
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=copy.ORIGIN["audit_updated"].format(
                agreement=row.agreement_code, status=row.result_status
            )[:500],
            changes=changes,
        )
        await self._event(row, "origin_worksheet.updated", fields=sorted(changes))
        return await self._fresh(row)

    async def confirm(
        self, worksheet_id: uuid.UUID, *, expected_version: int
    ) -> OriginWorksheetRead:
        row = await self._writable(worksheet_id)
        # Status before version: a repeated confirm with the old ETag still gets this answer.
        if row.confirmed_at is not None:
            raise _conflict("origin_worksheet_confirmed")
        if row.result_status != OriginStatus.PASS.value:
            raise _conflict("origin_worksheet_not_passing")
        ensure_version(expected_version, row.version)
        draft = _Draft.of(row)
        result = await self._compute(draft)
        if result.status is not OriginStatus.PASS:
            # The agreement's data changed since the last check: nothing is confirmed.
            raise _conflict("origin_worksheet_not_passing")
        previous = row.result
        self._fill(row, draft, result)
        row.confirmed_at = clock.now()
        row.decided_by = self._ctx.actor_id
        self._touch(row)
        await self._r.worksheets.flush()
        confirm_changes: dict[str, Any] = {
            "confirmed_at": {"from": None, "to": row.confirmed_at.isoformat()}
        }
        if row.result != previous:
            # Recomputed against today's agreement data: the evidence changed while passing.
            confirm_changes["result"] = {"from": previous, "to": row.result}
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.APPROVE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=copy.ORIGIN["audit_confirmed"].format(agreement=row.agreement_code)[:500],
            changes=confirm_changes,
        )
        await self._event(row, "origin_worksheet.confirmed")
        return await self._fresh(row)

    # ---------------------------------------------------------------- write helpers

    @staticmethod
    def _apply(draft: _Draft, data: OriginWorksheetUpdate) -> _Draft:
        sent = data.model_fields_set
        changes: dict[str, Any] = {}
        for name in (
            "agreement_code",
            "hs_code",
            "price_basis",
            "price_amount",
            "price_currency",
            "valid_from",
        ):
            if name in sent:
                changes[name] = getattr(data, name)
        for name in ("valid_to", *_TRADING_FIELDS):
            # Clearable: null in the body clears the field.
            if name in sent:
                changes[name] = getattr(data, name)
        currency = changes.get("price_currency", draft.price_currency)
        if data.inputs is not None:
            changes["inputs"] = [_stored_input(i, currency) for i in data.inputs]
        return replace(draft, **changes)

    async def _supersede(
        self, old: OriginWorksheet, draft: _Draft, result: OriginResult
    ) -> OriginWorksheetRead:
        """A confirmed worksheet is locked: archive it and create the next revision."""
        old.archived_at = clock.now()
        self._touch(old)
        await self._r.worksheets.flush()
        new = await self._insert(
            old.product_id, draft, result, supersedes=old.id, revision_no=old.revision_no + 1
        )
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.ARCHIVE,
            subject_type=SUBJECT,
            subject_id=old.id,
            summary=copy.ORIGIN["audit_superseded"].format(agreement=old.agreement_code)[:500],
            changes={
                "archived_at": {"from": None, "to": old.archived_at.isoformat()},
                "superseded_by": {"from": None, "to": str(new.id)},
            },
        )
        await self._event(old, "origin_worksheet.superseded", superseded_by=str(new.id))
        await self._audit_created(new, draft)
        await self._event(new, "origin_worksheet.created", supersedes_id=str(old.id))
        return await self._fresh(new)

    async def _insert(
        self,
        product_id: uuid.UUID,
        draft: _Draft,
        result: OriginResult,
        *,
        supersedes: uuid.UUID | None,
        revision_no: int,
    ) -> OriginWorksheet:
        row = OriginWorksheet(
            id=new_id(),
            tenant_id=self._ctx.tenant_id,
            product_id=product_id,
            supersedes_id=supersedes,
            revision_no=revision_no,
            version=1,
            created_by=self._ctx.actor_id,
            updated_by=self._ctx.actor_id,
        )
        self._fill(row, draft, result)
        return await self._r.worksheets.add(row)

    @staticmethod
    def _fill(row: OriginWorksheet, draft: _Draft, result: OriginResult) -> None:
        assert draft.valid_from is not None
        row.agreement_code = draft.agreement_code
        row.hs_code = draft.hs_code
        row.price_basis = draft.price_basis.value
        row.price_amount = draft.price_amount
        row.price_currency = draft.price_currency
        row.inputs = draft.inputs
        row.valid_from = draft.valid_from
        row.valid_to = draft.valid_to
        row.exporting_country = draft.exporting_country
        row.importing_country = draft.importing_country
        row.result = result.model_dump(mode="json")
        row.result_status = result.status.value

    async def _audit_created(self, row: OriginWorksheet, draft: _Draft) -> None:
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=row.id,
            summary=copy.ORIGIN["audit_created"].format(
                agreement=row.agreement_code, status=row.result_status
            )[:500],
            changes=changes_between({}, draft.snapshot(row.result_status)),
        )

    async def _writable(self, worksheet_id: uuid.UUID) -> OriginWorksheet:
        """The locked worksheet; an archived one is 409 (before any version comparison)."""
        row = await self._r.worksheets.get_one(worksheet_id, lock=True)
        if row is None:
            raise NotFoundError(copy.ORIGIN["worksheet_not_found"])
        if row.archived_at is not None:
            raise _archived()
        return row

    def _touch(self, row: OriginWorksheet) -> None:
        row.version += 1
        row.updated_by = self._ctx.actor_id

    async def _event(self, row: OriginWorksheet, type_: str, **extra: Any) -> None:
        await self._r.events.append(
            self._ctx,
            type=type_,
            subject_type=SUBJECT,
            subject_id=row.id,
            payload={
                "label": copy.ORIGIN_EVENTS[type_],
                "product_id": str(row.product_id),
                "agreement_code": row.agreement_code,
                "result_status": row.result_status,
                "revision_no": row.revision_no,
                **extra,
            },
        )

    # ================================================================ reads

    async def get(self, worksheet_id: uuid.UUID) -> OriginWorksheetRead:
        row = await self._r.worksheets.get_one(worksheet_id)
        if row is None:
            raise NotFoundError(copy.ORIGIN["worksheet_not_found"])
        return self._read(row)

    async def list_for_product(
        self,
        product_id: uuid.UUID,
        *,
        agreement_code: str | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> Page[OriginWorksheetRead]:
        ensure_can_see_archived(self._permissions, include_archived)
        await self._product(product_id, live=False)
        rows, next_cursor = await self._r.worksheets.for_product(
            product_id,
            agreement_code=agreement_code.strip().upper() if agreement_code else None,
            include_archived=include_archived,
            cursor=cursor,
            limit=limit,
        )
        return Page(items=[self._read(r) for r in rows], next_cursor=next_cursor)

    async def _fresh(self, row: OriginWorksheet) -> OriginWorksheetRead:
        await self._r.worksheets.flush()
        await self._r.worksheets.refresh(row)
        return self._read(row)

    def _read(self, row: OriginWorksheet) -> OriginWorksheetRead:
        agreement = self._agreements.get(row.agreement_code)
        return OriginWorksheetRead(
            id=row.id,
            product_id=row.product_id,
            agreement_code=row.agreement_code,
            agreement_name=agreement.name if agreement else None,
            hs_code=row.hs_code,
            price_basis=PriceBasis(row.price_basis),
            price_amount=row.price_amount,
            price_currency=row.price_currency,
            inputs=[OriginInputRead.model_validate(i) for i in row.inputs],
            result=OriginResult.model_validate(row.result),
            result_status=OriginStatus(row.result_status),
            valid_from=row.valid_from,
            valid_to=row.valid_to,
            exporting_country=row.exporting_country,
            importing_country=row.importing_country,
            locked=row.confirmed_at is not None,
            confirmed_at=row.confirmed_at,
            decided_by=row.decided_by,
            supersedes_id=row.supersedes_id,
            revision_no=row.revision_no,
            archived_at=row.archived_at,
            version=row.version,
            created_at=row.created_at,
            updated_at=row.updated_at,
            created_by=row.created_by,
            updated_by=row.updated_by,
        )
