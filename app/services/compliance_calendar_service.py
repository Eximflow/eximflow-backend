"""Compliance calendar (CMP-01): registrations to renew, certificates and KYC files expiring,
incentive claim deadlines and export-proceeds deadlines in one list sorted by due date.

Read-only aggregation over existing tables, one bounded query per source. Claim and proceeds
deadlines are finance data: without `finance:read` they are left out. Licence, export-obligation
and scrip expiries have no source until E09; their kinds are accepted and return nothing. Nothing
here is ever marked done: closed claims and realised proceeds are not selected at all.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import date, timedelta

from app.core import copy
from app.core.exceptions import UnprocessableError
from app.core.tenancy import TenantContext
from app.packs.registry import get_pack
from app.repositories.compliance_calendar import ComplianceCalendarRepository
from app.repositories.identity import TenantRepository
from app.schemas.compliance_calendar import (
    FINANCE_KINDS,
    ComplianceCalendar,
    ComplianceItem,
    ComplianceKind,
)
from app.services.payments_support import pack_for, tenant_today

BEFORE_DAYS = 30
AHEAD_DAYS = 180
MAX_RANGE_DAYS = 400

# Where each record is shown in the app. The one place the routes live.
HREFS: dict[str, str] = {
    "company_registration": "/settings/registrations?id={id}",
    "product_certificate": "/products/{id}/certificates",
    "party_kyc_document": "/parties/{id}/kyc",
    "incentive_claim": "/payments/incentives?id={id}",
    "realisation_record": "/payments/realisation?id={id}",
}


def _error(code: str, **params: object) -> UnprocessableError:
    return UnprocessableError(copy.COMPLIANCE[code].format(**params), details={"code": code})


def resolve_range(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    """The window to list: today -30 .. +180 by default; one end given derives the other."""
    if start is None and end is None:
        start, end = today - timedelta(days=BEFORE_DAYS), today + timedelta(days=AHEAD_DAYS)
    elif start is None:
        assert end is not None
        start = end - timedelta(days=BEFORE_DAYS + AHEAD_DAYS)
    elif end is None:
        end = start + timedelta(days=BEFORE_DAYS + AHEAD_DAYS)
    if start > end:
        raise _error("calendar_range_invalid")
    if (end - start).days > MAX_RANGE_DAYS:
        raise _error("calendar_range_too_long", max_days=MAX_RANGE_DAYS)
    return start, end


class ComplianceCalendarService:
    def __init__(
        self,
        ctx: TenantContext,
        calendar: ComplianceCalendarRepository,
        tenants: TenantRepository,
        *,
        finance_visible: bool,
    ) -> None:
        self._ctx = ctx
        self._calendar = calendar
        self._tenants = tenants
        self._finance_visible = finance_visible

    async def calendar(
        self,
        *,
        start: date | None,
        end: date | None,
        kinds: Collection[ComplianceKind] | None,
    ) -> ComplianceCalendar:
        tenant = await self._tenants.get(self._ctx.tenant_id)
        start, end = resolve_range(start, end, tenant_today(tenant))
        wanted = set(kinds) if kinds else set(ComplianceKind)
        if not self._finance_visible:
            wanted -= FINANCE_KINDS
        home = pack_for(tenant).code
        items: list[ComplianceItem] = []
        if ComplianceKind.REGISTRATION_RENEWAL in wanted:
            items += await self._registrations(start, end, home)
        if ComplianceKind.CERTIFICATE_EXPIRY in wanted:
            items += await self._certificates(start, end, home)
        if ComplianceKind.CLAIM_DEADLINE in wanted:
            items += await self._claims(start, end)
        if ComplianceKind.REALISATION_DEADLINE in wanted:
            items += await self._realisations(start, end, home)
        items.sort(key=lambda i: (i.due_on, i.kind.value, i.id))
        return ComplianceCalendar(items=items)

    # ------------------------------------------------------------------ sources

    async def _registrations(self, start: date, end: date, home: str) -> list[ComplianceItem]:
        out: list[ComplianceItem] = []
        for r in await self._calendar.registrations(start, end):
            pack = get_pack(r.country)
            rtype = pack.registration_type(r.type_code)
            out.append(
                _item(
                    ComplianceKind.REGISTRATION_RENEWAL,
                    r.id,
                    copy.COMPLIANCE["registration_title"].format(
                        type=rtype.code if rtype else r.type_code, number=r.number
                    ),
                    r.due_on,
                    "company_registration",
                    pack.code if rtype else home,
                )
            )
        return out

    async def _certificates(self, start: date, end: date, home: str) -> list[ComplianceItem]:
        out: list[ComplianceItem] = []
        for c in await self._calendar.certificates(start, end):
            label = copy.CERTIFICATE_TYPE_LABELS.get(c.certificate_type, c.certificate_type)
            out.append(
                _item(
                    ComplianceKind.CERTIFICATE_EXPIRY,
                    c.id,
                    copy.COMPLIANCE["certificate_title"].format(
                        certificate=label, product=c.product_name
                    ),
                    c.due_on,
                    "product_certificate",
                    home,
                    href_id=c.product_id,
                )
            )
        for k in await self._calendar.kyc_documents(start, end):
            out.append(
                _item(
                    ComplianceKind.CERTIFICATE_EXPIRY,
                    k.id,
                    copy.COMPLIANCE["kyc_title"].format(
                        kind=copy.KYC_KIND_LABELS.get(k.kind, k.kind), party=k.party_name
                    ),
                    k.due_on,
                    "party_kyc_document",
                    home,
                    href_id=k.party_id,
                )
            )
        return out

    async def _claims(self, start: date, end: date) -> list[ComplianceItem]:
        out: list[ComplianceItem] = []
        for c in await self._calendar.claims(start, end):
            title = (
                copy.COMPLIANCE["claim_title"].format(
                    programme=c.programme_code, reference=c.declaration_ref
                )
                if c.declaration_ref
                else copy.COMPLIANCE["claim_title_no_reference"].format(programme=c.programme_code)
            )
            out.append(
                _item(
                    ComplianceKind.CLAIM_DEADLINE,
                    c.id,
                    title,
                    c.due_on,
                    "incentive_claim",
                    c.pack_code,
                )
            )
        return out

    async def _realisations(self, start: date, end: date, home: str) -> list[ComplianceItem]:
        out: list[ComplianceItem] = []
        for r in await self._calendar.realisations(start, end):
            title = (
                copy.COMPLIANCE["realisation_title"].format(invoice=r.invoice_ref)
                if r.invoice_ref
                else copy.COMPLIANCE["realisation_title_no_invoice"]
            )
            out.append(
                _item(
                    ComplianceKind.REALISATION_DEADLINE,
                    r.id,
                    title,
                    r.due_on,
                    "realisation_record",
                    home,
                )
            )
        return out


def _item(
    kind: ComplianceKind,
    record_id: uuid.UUID,
    title: str,
    due_on: date,
    subject_type: str,
    pack_code: str,
    *,
    href_id: uuid.UUID | None = None,
) -> ComplianceItem:
    rid = record_id
    return ComplianceItem(
        id=f"{kind.value}:{rid}",
        kind=kind,
        kind_label=copy.COMPLIANCE[kind.value],
        title=title,
        due_on=due_on,
        subject_type=subject_type,
        subject_id=rid,
        href=HREFS[subject_type].format(id=href_id if href_id is not None else rid),
        pack_code=pack_code,
        done=False,
    )
