"""Company and party bank accounts (SET-04, ONB-02, PTY-03d/06/07; ADR 0079).

- Every identifying field is encrypted at rest (ADR 0067); this service sees plaintext and masks
  it for people without `bank:reveal` (owner and finance see full values). Audit entries never
  carry full numbers.
- A company account of a currency can be the default: it prints on PIs and invoices in that
  currency and receives payments recorded in it.
- A party account must be verified by a second person (not whoever entered or last changed the
  details); any change to the details resets verification. Changing bank details is a
  never-automatic action: an approval proposing it is carried out only by that same verification
  (`BankVerificationApplier`), and verifying here settles such approvals.
"""

from __future__ import annotations

import builtins
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from app.core import clock, copy
from app.core.access_constants import (
    PARTY_BANK_SUBJECT,
    BankVerificationMethod,
    BankVerificationStatus,
)
from app.core.constants import AuditAction
from app.core.copy.statement_rules import STATEMENT_RULES  # --- #266 statement column rules
from app.core.diff import changes_between
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.http import ensure_version
from app.core.masking import last4, mask_tail
from app.core.permissions import Permission
from app.core.refund_account_constants import CHECKED_STATUSES, RefundAccountStatus
from app.core.tenancy import TenantContext
from app.models.company import CompanyBankAccount
from app.models.party_bank import PartyBankAccount
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.company import CompanyBankAccountRepository
from app.repositories.entity import LegalEntityRepository
from app.repositories.party import PartyRepository
from app.repositories.party_bank import PartyBankAccountRepository
from app.schemas.auth import CurrentUser
from app.schemas.company import (
    BankVerify,
    CompanyBankAccountCreate,
    CompanyBankAccountRead,
    CompanyBankAccountUpdate,
    PartyBankAccountCreate,
    PartyBankAccountRead,
    PartyBankAccountUpdate,
)
from app.schemas.pagination import Page
from app.schemas.statement_rule import (  # --- #266 statement column rules
    StatementCsvRule,
    StatementRulePreview,
    StatementRulePreviewIssue,
    StatementRulePreviewLine,
)
from app.services.entity_support import resolve_entity
from app.services.payments.csv_rules import (  # --- #266 statement column rules
    RuleColumnsError,
    rule_columns_error,
    rule_invalid,
    saved_rule,
    validate_rule,
)
from app.services.payments.statements import StatementError, parse_statement  # --- #266
from app.services.record_support import ensure_can_see_archived
from app.services.subject_access import ensure_not_archived
from app.validators.banking import validate_bic, validate_iban

COMPANY_SUBJECT = "company_bank_account"
# Fields shown masked unless the reader may see bank details in full.
MASKED_FIELDS = (
    "account_number",
    "iban",
    "swift_bic",
    "routing_code",
    "intermediary_swift",
    "ad_code",
)
# Changing anything but these resets a party account's verification.
NON_DETAIL_FIELDS = frozenset({"is_default"})
_ACCOUNT_NUMBER = re.compile(r"^[A-Z0-9]{4,34}$")
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
# --- #880 refund account: changing these voids the authority's validation of the account.
REFUND_DETAIL_FIELDS = (
    "account_number",
    "iban",
    "routing_code",
    "ad_code",
    "account_holder",
    "bank_name",
    "currency",
)
# Re-checks the entity's open claims after an account's refund status reset or its archive:
# (account id, archived). Wired by the API deps so this service needn't know about claims.
RefundRecheck = Callable[[uuid.UUID, bool], Awaitable[object]]
# --- end #880


class ApprovalSettler(Protocol):
    """Closes pending approvals about a subject decided on its own screen (ApprovalService)."""

    async def settle_internal(
        self,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        approved: bool,
        actor: CurrentUser,
        reason: str | None = None,
    ) -> builtins.list[uuid.UUID]: ...


@dataclass(frozen=True)
class BankSettings:
    cooling: timedelta = timedelta(hours=72)


# ---------------------------------------------------------------- pure helpers


def normalise_bank_values(values: dict[str, Any], *, country: str) -> dict[str, Any]:
    """Validate and normalise the identifying fields present in `values` (in place copy)."""
    out = dict(values)
    if out.get("account_number") is not None:
        number = "".join(str(out["account_number"]).split()).replace("-", "").upper()
        if not _ACCOUNT_NUMBER.match(number):
            raise _invalid("account_number", copy.BANK["account_number_invalid"])
        out["account_number"] = number
    if out.get("iban") is not None:
        result = validate_iban(str(out["iban"]))
        if not result.ok or result.value is None:
            raise _invalid("iban", copy.BANK["iban_invalid"].format(message=result.message))
        out["iban"] = result.value
    expected = str(out["iban"])[:2] if out.get("iban") else country
    for field in ("swift_bic", "intermediary_swift"):
        if out.get(field) is not None:
            result = validate_bic(
                str(out[field]), expected_country=expected if field == "swift_bic" else None
            )
            if not result.ok or result.value is None:
                raise _invalid(field, result.message or copy.BANK["swift_invalid"])
            out[field] = result.value
    if out.get("routing_code") is not None:
        code = "".join(str(out["routing_code"]).split()).upper()
        if out.get("routing_type") == "IFSC" and not _IFSC.match(code):
            raise _invalid("routing_code", copy.BANK["ifsc_invalid"])
        out["routing_code"] = code
    if out.get("ad_code") is not None:
        out["ad_code"] = "".join(str(out["ad_code"]).split())
    return out


# --- #266 statement column rules
PREVIEW_LINES = 20
PREVIEW_ISSUES = 100


# --- end #266


def _invalid(field: str, message: str) -> UnprocessableError:
    return UnprocessableError(message, details={"code": "bank_invalid", "field": field})


def masked_values(row: Any, reveal: bool) -> dict[str, Any]:
    values = {f: getattr(row, f, None) for f in MASKED_FIELDS}
    if reveal:
        return values
    return {f: mask_tail(v) for f, v in values.items()}


def audit_view(values: Mapping[str, Any]) -> dict[str, Any]:
    """What an audit entry may say about bank fields: masked numbers, never full ones."""
    return {
        k: (mask_tail(v) if k in MASKED_FIELDS and isinstance(v, str) else v)
        for k, v in values.items()
    }


def _bank_snapshot(row: Any, fields: builtins.list[str]) -> dict[str, Any]:
    return {f: _plain(getattr(row, f, None)) for f in fields}


def _plain(v: Any) -> Any:
    return v if v is None or isinstance(v, str | int | bool) else str(v)


def recently_changed(changed_at: datetime, cooling: timedelta, now: datetime) -> bool:
    return now - changed_at < cooling


def is_payable(row: PartyBankAccount, cooling: timedelta, now: datetime) -> bool:
    return (
        row.archived_at is None
        and row.verification_status == BankVerificationStatus.VERIFIED.value
        and not recently_changed(row.details_changed_at, cooling, now)
    )


class BankAccountService:
    def __init__(
        self,
        ctx: TenantContext,
        *,
        company: CompanyBankAccountRepository,
        party_accounts: PartyBankAccountRepository,
        parties: PartyRepository,
        audit: AuditRepository,
        events: EventRepository,
        reveal: bool,
        settler: ApprovalSettler | None = None,
        settings: BankSettings | None = None,
        permissions: frozenset[Permission] = frozenset(),
        entities: LegalEntityRepository | None = None,
        refund_recheck: RefundRecheck | None = None,  # --- #880 refund account
    ) -> None:
        self._ctx = ctx
        self._refund_recheck = refund_recheck  # --- #880 refund account
        self._entities = entities
        self._company = company
        self._party_accounts = party_accounts
        self._parties = parties
        self._audit = audit
        self._events = events
        self._reveal = reveal
        self._settler = settler
        self._settings = settings or BankSettings()
        self._permissions = permissions

    # ================================================================ company accounts

    async def list_company(
        self,
        *,
        currency: str | None = None,
        include_archived: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> Page[CompanyBankAccountRead]:
        ensure_can_see_archived(self._permissions, include_archived)
        rows, next_cursor = await self._company.search(
            currency=currency,
            include_archived=include_archived,
            cursor=cursor,
            limit=limit,
            entity_id=entity_id,
        )
        return Page(items=[self._company_read(r) for r in rows], next_cursor=next_cursor)

    async def get_company(self, account_id: uuid.UUID) -> CompanyBankAccountRead:
        return self._company_read(await self._require_company(account_id))

    async def create_company(
        self,
        data: CompanyBankAccountCreate,
        *,
        auto_default: bool = True,  # --- #690: False from onboarding import review
    ) -> CompanyBankAccountRead:
        values = normalise_bank_values(data.model_dump(), country=data.country)
        self._require_number(values)
        # --- #883 bank advice chase
        await self._check_bank_party(values.get("bank_party_id"))
        # --- end #883
        # The account belongs to a legal entity; one default per entity and currency (ADR 0130).
        requested = values.pop("entity_id", None)
        entity_id = (
            await resolve_entity(self._entities, requested) if self._entities is not None else None
        )
        make_default = values.pop("is_default") or (
            auto_default  # --- #690: an imported account never becomes the default by itself
            and await self._company.default_for(data.currency, entity_id=entity_id) is None
        )
        if make_default:
            await self._company.clear_default(data.currency, entity_id=entity_id)
        row = await self._company.add(
            CompanyBankAccount(
                tenant_id=self._ctx.tenant_id,
                entity_id=entity_id,
                is_default=make_default,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **values,
            )
        )
        await self._log_company(row, AuditAction.CREATE, "added", "created", None)
        return self._company_read(row)

    async def update_company(
        self, account_id: uuid.UUID, data: CompanyBankAccountUpdate, *, expected_version: int
    ) -> CompanyBankAccountRead:
        row = await self._require_company(account_id, lock=True)
        ensure_version(expected_version, row.version)
        changes = data.model_dump(exclude_unset=True)
        country = changes.get("country") or row.country
        changes = normalise_bank_values(changes, country=country)
        # --- #883 bank advice chase
        if "bank_party_id" in changes:
            await self._check_bank_party(changes["bank_party_id"])
        # --- end #883
        fields = sorted(changes)
        before = _bank_snapshot(row, fields)
        for field, value in changes.items():
            setattr(row, field, value)
        self._require_number({"account_number": row.account_number, "iban": row.iban})
        # --- #880 refund account: the authority validated the old details; new ones go back to
        # `registered` until a person checks again.
        refund_reset: dict[str, Any] | None = None
        status_before = row.refund_account_status
        if status_before in CHECKED_STATUSES and any(
            before[f] != _plain(getattr(row, f)) for f in REFUND_DETAIL_FIELDS if f in before
        ):
            row.refund_account_status = RefundAccountStatus.REGISTERED.value
            refund_reset = {
                "refund_account_status": {
                    "from": status_before,
                    "to": RefundAccountStatus.REGISTERED.value,
                }
            }
        # --- end #880
        if changes.get("is_default") or ("currency" in changes and row.is_default):
            await self._company.clear_default(row.currency, keep=row.id, entity_id=row.entity_id)
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._company.flush()
        await self._company.refresh(row)
        diff = changes_between(audit_view(before), audit_view(_bank_snapshot(row, fields)))
        if refund_reset:  # --- #880 refund account
            diff.update(refund_reset)
        if diff:
            await self._log_company(row, AuditAction.UPDATE, "updated", "updated", diff)
        if refund_reset and self._refund_recheck is not None:  # --- #880 refund account
            await self._refund_recheck(row.id, False)
        return self._company_read(row)

    async def archive_company(self, account_id: uuid.UUID, *, expected_version: int) -> None:
        row = await self._require_company(account_id, lock=True)
        ensure_version(expected_version, row.version)
        row.archived_at = clock.now()
        row.is_default = False
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._company.flush()
        await self._log_company(row, AuditAction.DELETE, "archived", "archived", None)
        # --- #880 refund account: an archived account stops counting for the entity's claims.
        if (
            row.refund_account_status != RefundAccountStatus.NONE.value
            and self._refund_recheck is not None
        ):
            await self._refund_recheck(row.id, True)
        # --- end #880

    # --- #266 statement column rules
    async def set_statement_rule(
        self, account_id: uuid.UUID, rule: StatementCsvRule, *, expected_version: int
    ) -> CompanyBankAccountRead:
        validate_rule(rule)
        return await self._write_rule(
            account_id, rule.model_dump(mode="json"), expected_version, "rule_saved_summary"
        )

    async def clear_statement_rule(
        self, account_id: uuid.UUID, *, expected_version: int
    ) -> CompanyBankAccountRead:
        return await self._write_rule(account_id, None, expected_version, "rule_removed_summary")

    async def _write_rule(
        self,
        account_id: uuid.UUID,
        new: dict[str, Any] | None,
        expected_version: int,
        summary_key: str,
    ) -> CompanyBankAccountRead:
        row = await self._require_company(account_id, lock=True)
        ensure_version(expected_version, row.version)
        before = row.statement_csv_rule
        row.statement_csv_rule = new
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._company.flush()
        await self._company.refresh(row)
        diff = changes_between({"statement_csv_rule": before}, {"statement_csv_rule": new})
        if diff:
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=COMPANY_SUBJECT,
                subject_id=row.id,
                summary=STATEMENT_RULES[summary_key].format(label=row.label),
                changes=diff,
            )
            await self._events.append(
                self._ctx,
                type=f"{COMPANY_SUBJECT}.updated",
                subject_type=COMPANY_SUBJECT,
                subject_id=row.id,
                payload={"currency": row.currency, "is_default": row.is_default},
            )
        return self._company_read(row)

    async def preview_statement_rule(
        self, account_id: uuid.UUID, data: bytes, *, rule: StatementCsvRule | None
    ) -> StatementRulePreview:
        """The first lines a rule reads from a file (the given rule, else the saved one); writes
        nothing."""
        account = await self._require_company(account_id)
        use = rule or saved_rule(account)
        if use is None:
            raise rule_invalid("reason_no_rule")
        try:
            parsed = parse_statement(data, default_currency=account.currency, rule=use)
        except RuleColumnsError as err:
            raise rule_columns_error(err) from err
        except StatementError as err:
            raise UnprocessableError(
                STATEMENT_RULES["statement_rule_file"].format(detail=err.detail),
                details={"code": "statement_rule_file", "reason": err.code},
            ) from err
        both = [(ln, "credit") for ln in parsed.lines] + [(ln, "debit") for ln in parsed.debits]
        both.sort(key=lambda p: p[0].line_no)
        return StatementRulePreview(
            lines=[
                StatementRulePreviewLine(
                    line_no=ln.line_no,
                    direction=kind,
                    value_date=ln.value_date,
                    amount=ln.amount,
                    currency=ln.currency,
                    counterparty=ln.payer_name,
                    reference=ln.bank_reference,
                    description=ln.description,
                )
                for ln, kind in both[:PREVIEW_LINES]
            ],
            issues=[
                StatementRulePreviewIssue(line_no=i.line_no, code=i.code, detail=i.detail)
                for i in parsed.issues[:PREVIEW_ISSUES]
            ],
            issue_count=len(parsed.issues),
            issues_truncated=len(parsed.issues) > PREVIEW_ISSUES,
        )

    # --- end #266

    async def _require_company(
        self, account_id: uuid.UUID, *, lock: bool = False
    ) -> CompanyBankAccount:
        row = await self._company.get_live(account_id, lock=lock)
        if row is None:
            raise NotFoundError(copy.BANK["account_not_found"])
        return row

    def _company_read(self, row: CompanyBankAccount) -> CompanyBankAccountRead:
        return CompanyBankAccountRead(
            **self._base_read(row),
            kind=row.kind,
            entity_id=row.entity_id,
            # --- #880 refund account
            refund_account_status=RefundAccountStatus(row.refund_account_status),
            refund_account_checked_on=row.refund_account_checked_on,
            refund_account_note=row.refund_account_note,
            # --- end #880
            # --- #883 bank advice chase
            bank_party_id=row.bank_party_id,
            # --- end #883
            statement_csv_rule=saved_rule(row),  # --- #266 statement column rules
        )

    # --- #883 bank advice chase
    async def _check_bank_party(self, party_id: uuid.UUID | None) -> None:
        """The bank party of a company account: a live party of this workspace (RLS hides
        another's, so its id is "not found") that holds the role `bank`."""
        from app.core.constants import PartyRole
        from app.core.copy.bank_advice_chase import BANK_ADVICE

        if party_id is None:
            return
        party = await self._parties.get_live(party_id)
        if party is None:
            raise UnprocessableError(
                BANK_ADVICE["bank_party_not_found"],
                details={"code": "bank_party_not_found", "field": "bank_party_id"},
            )
        if PartyRole.BANK.value not in (party.roles or []):
            raise UnprocessableError(
                BANK_ADVICE["bank_party_role"],
                details={"code": "bank_party_role", "field": "bank_party_id"},
            )

    # --- end #883

    async def _log_company(
        self,
        row: CompanyBankAccount,
        action: AuditAction,
        copy_key: str,
        event: str,
        diff: dict[str, Any] | None,
    ) -> None:
        await self._audit.record(
            self._ctx,
            action=action,
            subject_type=COMPANY_SUBJECT,
            subject_id=row.id,
            summary=copy.BANK[copy_key].format(label=row.label),
            changes=diff,
        )
        await self._events.append(
            self._ctx,
            type=f"{COMPANY_SUBJECT}.{event}",
            subject_type=COMPANY_SUBJECT,
            subject_id=row.id,
            payload={"currency": row.currency, "is_default": row.is_default},
        )

    # ================================================================ party accounts

    async def list_party(self, party_id: uuid.UUID) -> builtins.list[PartyBankAccountRead]:
        await self._require_party(party_id)
        now = clock.now()
        return [self._party_read(r, now) for r in await self._party_accounts.for_party(party_id)]

    async def get_party_account(
        self, party_id: uuid.UUID, account_id: uuid.UUID
    ) -> PartyBankAccountRead:
        return self._party_read(
            await self._require_party_account(party_id, account_id), clock.now()
        )

    async def create_party_account(
        self, party_id: uuid.UUID, data: PartyBankAccountCreate
    ) -> PartyBankAccountRead:
        await self._require_party(party_id, write=True)
        actor = self._actor()
        values = normalise_bank_values(data.model_dump(), country=data.country)
        self._require_number(values)
        make_default = values.pop("is_default") or not any(
            r.currency == data.currency for r in await self._party_accounts.for_party(party_id)
        )
        if make_default:
            await self._party_accounts.clear_default(party_id, data.currency)
        now = clock.now()
        row = await self._party_accounts.add(
            PartyBankAccount(
                tenant_id=self._ctx.tenant_id,
                party_id=party_id,
                is_default=make_default,
                verification_status=BankVerificationStatus.UNVERIFIED.value,
                details_changed_by=actor,
                details_changed_at=now,
                created_by=actor,
                updated_by=actor,
                **values,
            )
        )
        await self._log_party(row, AuditAction.CREATE, copy.BANK["added"], "created", None)
        return self._party_read(row, now)

    async def update_party_account(
        self,
        party_id: uuid.UUID,
        account_id: uuid.UUID,
        data: PartyBankAccountUpdate,
        *,
        expected_version: int,
    ) -> PartyBankAccountRead:
        row = await self._require_party_account(party_id, account_id, lock=True, write=True)
        ensure_version(expected_version, row.version)
        actor = self._actor()
        changes = data.model_dump(exclude_unset=True)
        changes = normalise_bank_values(changes, country=changes.get("country") or row.country)
        fields = sorted(changes)
        before = _bank_snapshot(row, fields)
        for field, value in changes.items():
            setattr(row, field, value)
        self._require_number({"account_number": row.account_number, "iban": row.iban})
        after = _bank_snapshot(row, fields)
        detail_changed = any(before[f] != after[f] for f in fields if f not in NON_DETAIL_FIELDS)
        now = clock.now()
        was_verified = row.verification_status == BankVerificationStatus.VERIFIED.value
        if detail_changed:
            row.verification_status = BankVerificationStatus.UNVERIFIED.value
            row.verified_by = None
            row.verified_at = None
            row.verification_method = None
            row.verification_note = None
            row.details_changed_by = actor
            row.details_changed_at = now
        if changes.get("is_default") or ("currency" in changes and row.is_default):
            await self._party_accounts.clear_default(party_id, row.currency, keep=row.id)
        row.version += 1
        row.updated_by = actor
        await self._party_accounts.flush()
        await self._party_accounts.refresh(row)
        diff = changes_between(audit_view(before), audit_view(after))
        if detail_changed and was_verified:
            diff["verification_status"] = {"from": "verified", "to": "unverified"}
        if diff:
            summary = copy.BANK["verification_reset" if detail_changed else "updated"]
            await self._log_party(
                row,
                AuditAction.UPDATE,
                summary,
                "updated",
                diff,
                extra={"verification_reset": detail_changed},
            )
        return self._party_read(row, now)

    async def archive_party_account(
        self, party_id: uuid.UUID, account_id: uuid.UUID, *, expected_version: int
    ) -> None:
        row = await self._require_party_account(party_id, account_id, lock=True, write=True)
        ensure_version(expected_version, row.version)
        row.archived_at = clock.now()
        row.is_default = False
        row.version += 1
        row.updated_by = self._ctx.actor_id
        await self._party_accounts.flush()
        await self._log_party(row, AuditAction.DELETE, copy.BANK["archived"], "archived", None)

    async def verify_party_account(
        self, current: CurrentUser, party_id: uuid.UUID, account_id: uuid.UUID, data: BankVerify
    ) -> PartyBankAccountRead:
        row = await self._require_party_account(party_id, account_id, lock=True, write=True)
        await self.verify(row, current, data.method, data.note)
        if self._settler is not None:
            await self._settler.settle_internal(
                PARTY_BANK_SUBJECT, row.id, approved=True, actor=current
            )
        return self._party_read(row, clock.now())

    async def verify(
        self,
        row: PartyBankAccount,
        current: CurrentUser,
        method: BankVerificationMethod,
        note: str | None,
    ) -> None:
        """The second-person rule, shared by the verify endpoint and the approval applier."""
        if Permission.BANK_VERIFY not in current.permissions:
            raise PermissionDeniedError(copy.BANK["verify_permission"])
        if row.archived_at is not None:
            raise ConflictError(copy.BANK["archived_account"])
        if row.verification_status == BankVerificationStatus.VERIFIED.value:
            raise ConflictError(copy.BANK["already_verified"], details={"code": "already_verified"})
        if current.user_id in {row.created_by, row.details_changed_by}:
            raise PermissionDeniedError(
                copy.BANK["verify_second_person"], details={"code": "second_person_required"}
            )
        now = clock.now()
        row.verification_status = BankVerificationStatus.VERIFIED.value
        row.verified_by = current.user_id
        row.verified_at = now
        row.verification_method = method.value
        row.verification_note = note
        row.version += 1
        row.updated_by = current.user_id
        await self._party_accounts.flush()
        await self._party_accounts.refresh(row)
        await self._log_party(
            row,
            AuditAction.APPROVE,
            copy.BANK["verified"].format(label=row.label, method=method.value.replace("_", " ")),
            "verified",
            {"verification_status": {"from": "unverified", "to": "verified"}},
            extra={"method": method.value},
        )

    async def _require_party(self, party_id: uuid.UUID, *, write: bool = False) -> None:
        """An archived party's accounts stay readable; writes to them answer 409 until the party
        is restored (like its other sub-records, ADR 0074 §4)."""
        party = await self._parties.get(party_id)
        if party is None:
            raise NotFoundError("Party not found.", context={"party_id": str(party_id)})
        if write:
            ensure_not_archived(party.archived_at)

    async def _require_party_account(
        self,
        party_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        lock: bool = False,
        write: bool = False,
    ) -> PartyBankAccount:
        await self._require_party(party_id, write=write)
        row = await self._party_accounts.get_for_party(party_id, account_id, lock=lock)
        if row is None:
            raise NotFoundError(copy.BANK["account_not_found"])
        return row

    def _party_read(self, row: PartyBankAccount, now: datetime) -> PartyBankAccountRead:
        recent = recently_changed(row.details_changed_at, self._settings.cooling, now)
        return PartyBankAccountRead(
            created_by=row.created_by,
            **self._base_read(row),
            party_id=row.party_id,
            verification_status=BankVerificationStatus(row.verification_status),
            verified_by=row.verified_by,
            verified_at=row.verified_at,
            verification_method=(
                BankVerificationMethod(row.verification_method) if row.verification_method else None
            ),
            verification_note=row.verification_note,
            details_changed_by=row.details_changed_by,
            details_changed_at=row.details_changed_at,
            cooling_ends_at=row.details_changed_at + self._settings.cooling,
            recently_changed=recent,
            payable=is_payable(row, self._settings.cooling, now),
        )

    async def _log_party(
        self,
        row: PartyBankAccount,
        action: AuditAction,
        summary_template: str,
        event: str,
        diff: dict[str, Any] | None,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        summary = summary_template.format(label=row.label, method="")
        await self._audit.record(
            self._ctx,
            action=action,
            subject_type=PARTY_BANK_SUBJECT,
            subject_id=row.id,
            summary=summary[:500],
            changes=diff,
        )
        # The party's own history shows it too (PTY-03k).
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type="party",
            subject_id=row.party_id,
            summary=summary[:500],
        )
        await self._events.append(
            self._ctx,
            type=f"{PARTY_BANK_SUBJECT}.{event}",
            subject_type=PARTY_BANK_SUBJECT,
            subject_id=row.id,
            payload={
                "party_id": str(row.party_id),
                "currency": row.currency,
                "verification_status": row.verification_status,
                **(extra or {}),
            },
        )

    # ================================================================ shared

    def _base_read(self, row: CompanyBankAccount | PartyBankAccount) -> dict[str, Any]:
        shown = masked_values(row, self._reveal)
        return {
            "id": row.id,
            "label": row.label,
            "currency": row.currency,
            "country": row.country,
            "account_holder": row.account_holder,
            "bank_name": row.bank_name,
            "bank_address": row.bank_address,
            "account_number": shown["account_number"],
            "iban": shown["iban"],
            "swift_bic": shown["swift_bic"],
            "routing_code": shown["routing_code"],
            "routing_type": row.routing_type,
            "intermediary_bank": row.intermediary_bank,
            "intermediary_swift": shown["intermediary_swift"],
            "account_last4": last4(row.account_number) or last4(row.iban),
            "masked": not self._reveal,
            "is_default": row.is_default,
            "archived_at": row.archived_at,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            **({"ad_code": shown["ad_code"]} if isinstance(row, CompanyBankAccount) else {}),
        }

    @staticmethod
    def _require_number(values: Mapping[str, Any]) -> None:
        if not values.get("account_number") and not values.get("iban"):
            raise UnprocessableError(
                copy.BANK["number_required"], details={"code": "bank_number_required"}
            )

    def _actor(self) -> uuid.UUID:
        if self._ctx.actor_id is None:
            raise PermissionDeniedError(copy.BANK["verify_permission"])
        return self._ctx.actor_id
