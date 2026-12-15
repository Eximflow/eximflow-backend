"""Compliance calendar service (CMP-01) with fake repositories: the window rules, the merge and
sort, the permission filter, labels, titles and hrefs. Hermetic, synthetic data."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import clock
from app.core.constants import ActorType
from app.core.exceptions import UnprocessableError
from app.core.tenancy import TenantContext
from app.repositories.compliance_calendar import (
    CertificateDue,
    ClaimDue,
    KycDue,
    RealisationDue,
    RegistrationDue,
)
from app.schemas.compliance_calendar import ComplianceKind
from app.services.compliance_calendar_service import (
    HREFS,
    ComplianceCalendarService,
    resolve_range,
)

TODAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _id() -> uuid.UUID:
    return uuid.uuid4()


class FakeCalendar:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.registration_rows: list[RegistrationDue] = []
        self.certificate_rows: list[CertificateDue] = []
        self.kyc_rows: list[KycDue] = []
        self.claim_rows: list[ClaimDue] = []
        self.realisation_rows: list[RealisationDue] = []

    async def registrations(self, start: date, end: date) -> list[RegistrationDue]:
        self.calls.append("registrations")
        return self.registration_rows

    async def certificates(self, start: date, end: date) -> list[CertificateDue]:
        self.calls.append("certificates")
        return self.certificate_rows

    async def kyc_documents(self, start: date, end: date) -> list[KycDue]:
        self.calls.append("kyc")
        return self.kyc_rows

    async def claims(self, start: date, end: date) -> list[ClaimDue]:
        self.calls.append("claims")
        return self.claim_rows

    async def realisations(self, start: date, end: date) -> list[RealisationDue]:
        self.calls.append("realisations")
        return self.realisation_rows


class FakeTenants:
    def __init__(self, country: str = "IN") -> None:
        self.tenant = SimpleNamespace(country=country, timezone="Asia/Kolkata")

    async def get(self, tenant_id: uuid.UUID) -> Any:
        return self.tenant


def _service(
    fake: FakeCalendar, *, finance: bool = True, country: str = "IN"
) -> ComplianceCalendarService:
    ctx = TenantContext(tenant_id=_id(), actor_type=ActorType.SYSTEM)
    return ComplianceCalendarService(
        ctx,
        fake,  # type: ignore[arg-type]
        FakeTenants(country),  # type: ignore[arg-type]
        finance_visible=finance,
    )


@pytest.fixture(autouse=True)
def frozen() -> Any:
    with clock.frozen_at(NOW):
        yield


# ---------------------------------------------------------------- the window


def test_default_window() -> None:
    assert resolve_range(None, None, TODAY) == (date(2026, 11, 1), date(2027, 5, 30))


def test_one_end_given_derives_the_other() -> None:
    assert resolve_range(date(2027, 1, 1), None, TODAY) == (date(2027, 1, 1), date(2027, 7, 30))
    assert resolve_range(None, date(2027, 7, 30), TODAY) == (date(2027, 1, 1), date(2027, 7, 30))


def test_exactly_400_days_is_allowed_401_is_not() -> None:
    assert resolve_range(date(2026, 1, 1), date(2027, 2, 5), TODAY)
    with pytest.raises(UnprocessableError) as e:
        resolve_range(date(2026, 1, 1), date(2027, 2, 6), TODAY)
    assert e.value.details["code"] == "calendar_range_too_long"


def test_start_after_end_is_refused() -> None:
    with pytest.raises(UnprocessableError) as e:
        resolve_range(date(2027, 1, 2), date(2027, 1, 1), TODAY)
    assert e.value.details["code"] == "calendar_range_invalid"


# ---------------------------------------------------------------- the merge


async def test_items_merge_sorted_by_date_then_kind() -> None:
    fake = FakeCalendar()
    reg, cert, product, party, kyc, claim, real = (_id() for _ in range(7))
    fake.registration_rows = [
        RegistrationDue(reg, "IN", "LUT", "AD2704260012345", date(2026, 12, 9))
    ]
    fake.certificate_rows = [CertificateDue(cert, product, "Acetone", "sds", date(2026, 12, 5))]
    fake.kyc_rows = [KycDue(kyc, party, "Rhein Synthetic", "trade_licence", date(2026, 12, 9))]
    fake.claim_rows = [ClaimDue(claim, "IN", "RODTEP", "1234567", date(2026, 12, 7))]
    fake.realisation_rows = [RealisationDue(real, "INV-1", date(2026, 12, 8))]
    out = await _service(fake).calendar(start=None, end=None, kinds=None)
    assert [(i.kind.value, i.due_on.day) for i in out.items] == [
        ("certificate_expiry", 5),
        ("claim_deadline", 7),
        ("realisation_deadline", 8),
        ("certificate_expiry", 9),
        ("registration_renewal", 9),
    ]
    by_id = {i.subject_id: i for i in out.items}
    assert by_id[cert].href == f"/products/{product}/certificates"
    assert by_id[kyc].href == f"/parties/{party}/kyc"
    assert by_id[claim].href == f"/payments/incentives?id={claim}"
    assert by_id[real].href == f"/payments/realisation?id={real}"
    assert by_id[reg].href == f"/settings/registrations?id={reg}"
    assert by_id[real].title == "Proceeds of invoice INV-1 are due"
    assert all(not i.done for i in out.items)


def test_every_subject_type_has_a_route() -> None:
    assert set(HREFS) == {
        "company_registration",
        "product_certificate",
        "party_kyc_document",
        "incentive_claim",
        "realisation_record",
    }


async def test_registration_pack_comes_from_the_type_else_the_home_pack() -> None:
    fake = FakeCalendar()
    known, unknown = _id(), _id()
    fake.registration_rows = [
        RegistrationDue(known, "IN", "LUT", "AD2704260012345", date(2026, 12, 9)),
        RegistrationDue(unknown, "IN", "NOT_A_TYPE", "X1", date(2026, 12, 10)),
    ]
    items = (await _service(fake, country="AE").calendar(start=None, end=None, kinds=None)).items
    assert [(i.subject_id, i.pack_code) for i in items] == [(known, "IN"), (unknown, "AE")]
    assert items[1].title == "NOT_A_TYPE X1 expires"


async def test_missing_references_fall_back_to_plain_titles() -> None:
    fake = FakeCalendar()
    fake.claim_rows = [ClaimDue(_id(), "IN", "RODTEP", None, date(2026, 12, 7))]
    fake.realisation_rows = [RealisationDue(_id(), None, date(2026, 12, 8))]
    items = (await _service(fake).calendar(start=None, end=None, kinds=None)).items
    assert [i.title for i in items] == ["RODTEP claim is due", "Export proceeds are due"]


# ---------------------------------------------------------------- kinds and permissions


async def test_kind_filter_queries_only_the_wanted_sources() -> None:
    fake = FakeCalendar()
    await _service(fake).calendar(start=None, end=None, kinds=[ComplianceKind.REGISTRATION_RENEWAL])
    assert fake.calls == ["registrations"]


async def test_certificate_kind_reads_certificates_and_kyc() -> None:
    fake = FakeCalendar()
    await _service(fake).calendar(start=None, end=None, kinds=[ComplianceKind.CERTIFICATE_EXPIRY])
    assert fake.calls == ["certificates", "kyc"]


async def test_finance_sources_are_not_even_queried_without_finance_read() -> None:
    fake = FakeCalendar()
    await _service(fake, finance=False).calendar(start=None, end=None, kinds=None)
    assert "claims" not in fake.calls
    assert "realisations" not in fake.calls
    assert fake.calls == ["registrations", "certificates", "kyc"]


async def test_sourceless_kinds_return_nothing_and_query_nothing() -> None:
    fake = FakeCalendar()
    out = await _service(fake).calendar(
        start=None,
        end=None,
        kinds=[ComplianceKind.LICENCE_EXPIRY, ComplianceKind.EO_DUE, ComplianceKind.SCRIP_EXPIRY],
    )
    assert out.items == []
    assert fake.calls == []
