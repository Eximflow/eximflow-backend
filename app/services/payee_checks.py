"""Money going to a party's bank account (ADR 0079): the account must be verified by a second
person and not changed recently. Wired into approvals two ways:

- `payee_risk_flags`: `ApprovalService.propose` adds them to a "move money" approval, so the
  Approvals screen shows why it is risky;
- `payee_guard`: an approval guard that refuses to approve the payment while the account is
  unverified, recently changed, archived or someone else's, or when a supplier is paid without
  naming one of their accounts.

And `BankVerificationApplier`: approving a "change bank details" approval verifies the account,
under the same second-person rule as the verify endpoint.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from app.core import clock, copy
from app.core.access_constants import (
    PARTY_BANK_SUBJECT,
    RISK_BANK_MISSING,
    RISK_BANK_RECENTLY_CHANGED,
    RISK_BANK_UNVERIFIED,
    BankVerificationMethod,
    BankVerificationStatus,
)
from app.core.config import get_settings
from app.core.constants import PartyRole
from app.core.exceptions import ConflictError, NotFoundError
from app.core.tenancy import TenantContext
from app.models.approval import Approval
from app.repositories.approval import ApprovalRepositories
from app.repositories.party_bank import PartyBankAccountRepository
from app.schemas.auth import CurrentUser
from app.services.bank_account_service import BankAccountService, recently_changed

if TYPE_CHECKING:
    from app.services.approval_service import InternalDecision

# The payment payload names the payee's account by id (never by its numbers, hard rule 3).
PAYEE_KEY = "party_bank_account_id"

PAYEE_RISK_LABELS = {
    RISK_BANK_MISSING: "No matching bank account for this supplier",
    RISK_BANK_UNVERIFIED: "Supplier bank account was unverified or archived when proposed",
    RISK_BANK_RECENTLY_CHANGED: "Bank details were within the waiting period when proposed",
}


@dataclass(frozen=True)
class PayeeFinding:
    flag: str
    message: str


def cooling_period() -> timedelta:
    return timedelta(hours=get_settings().bank_change_cooling_hours)


def payee_account_id(payload: dict[str, object]) -> uuid.UUID | None:
    raw = payload.get(PAYEE_KEY)
    if raw is None:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


async def payee_findings(
    repos: ApprovalRepositories,
    *,
    party_id: uuid.UUID | None,
    payload: dict[str, object],
    now: datetime,
    cooling: timedelta,
) -> list[PayeeFinding]:
    account_id = payee_account_id(payload)
    if account_id is None:
        party = await repos.parties.get_live(party_id) if party_id is not None else None
        if party is not None and PartyRole.SUPPLIER.value in party.roles:
            return [PayeeFinding(RISK_BANK_MISSING, copy.BANK["payee_missing"])]
        return []
    account = await PartyBankAccountRepository(repos.session).get_any(account_id)
    if account is None or (party_id is not None and account.party_id != party_id):
        return [PayeeFinding(RISK_BANK_MISSING, copy.BANK["payee_wrong_party"])]
    if account.archived_at is not None:
        return [PayeeFinding(RISK_BANK_UNVERIFIED, copy.BANK["archived_account"])]
    findings: list[PayeeFinding] = []
    if account.verification_status != BankVerificationStatus.VERIFIED.value:
        findings.append(
            PayeeFinding(
                RISK_BANK_UNVERIFIED, copy.BANK["payee_not_verified"].format(label=account.label)
            )
        )
    if recently_changed(account.details_changed_at, cooling, now):
        hours = int(cooling.total_seconds() // 3600)
        findings.append(
            PayeeFinding(
                RISK_BANK_RECENTLY_CHANGED,
                copy.BANK["payee_recently_changed"].format(label=account.label, hours=hours),
            )
        )
    return findings


async def payee_risk_flags(
    repos: ApprovalRepositories, *, party_id: uuid.UUID | None, payload: dict[str, object]
) -> list[str]:
    found = await payee_findings(
        repos, party_id=party_id, payload=payload, now=clock.now(), cooling=cooling_period()
    )
    return [f.flag for f in found]


async def payee_guard(ctx: TenantContext, repos: ApprovalRepositories, approval: Approval) -> None:
    """Approval guard for "move money": refuse while the payee account isn't safe to pay."""
    found = await payee_findings(
        repos,
        party_id=approval.recipient_party_id,
        payload=dict(approval.payload),
        now=clock.now(),
        cooling=cooling_period(),
    )
    if found:
        raise ConflictError(
            found[0].message,
            details={"code": "payee_not_payable", "flags": [f.flag for f in found]},
        )


class BankVerificationApplier:
    """Carries out an approved "change bank details" approval: the approver verifies the account
    (ADR 0079). Rejecting leaves the account unverified."""

    def __init__(self, banks: BankAccountService, accounts: PartyBankAccountRepository) -> None:
        self._banks = banks
        self._accounts = accounts

    async def apply(self, decision: InternalDecision, actor: CurrentUser) -> None:
        if not decision.approved:
            return
        account_id = (
            decision.subject_id
            if decision.subject_type == PARTY_BANK_SUBJECT
            else payee_account_id(decision.payload)
        )
        row = await self._accounts.get_any(account_id) if account_id is not None else None
        if row is None:
            raise NotFoundError(copy.BANK["account_not_found"])
        raw_method = decision.payload.get("method")
        try:
            method = BankVerificationMethod(str(raw_method))
        except ValueError:
            method = BankVerificationMethod.OTHER
        note = decision.payload.get("note")
        await self._banks.verify(row, actor, method, str(note)[:500] if note else None)
