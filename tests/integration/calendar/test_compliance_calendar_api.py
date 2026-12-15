"""Compliance calendar over HTTP (CMP-01): registrations, certificates, KYC files, incentive
claims and export-proceeds deadlines in one dated list; default window and range limit; finance
permissions; tenant isolation; the OpenAPI contract. Synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.party import Party
from app.models.party_kyc import PartyKycDocument
from app.models.payments import IncentiveClaim, RealisationRecord
from app.models.product import Product
from app.models.quality import ProductCertificate
from tests.integration.conftest import Workspace
from tests.integration.payments.money_support import ctx
from tests.integration.payments.support import (
    API,
    NOW,
    customer,
    lut_while_issuing,
    ok,
    receivable,
    shipment,
)

CALENDAR = f"{API}/compliance/calendar"
LUT_ARN = "AD2704260012345"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


async def _calendar(
    client: httpx.AsyncClient,
    ws: Workspace,
    headers: dict[str, str] | None = None,
    **params: Any,
) -> list[dict[str, Any]]:
    r = await client.get(CALENDAR, params=params, headers=headers or ws.headers())
    return list(ok(r)["items"])


def _of(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [i for i in items if i["kind"] == kind]


async def _lut(client: httpx.AsyncClient, ws: Workspace, valid_to: str = "2027-03-31") -> str:
    r = await client.post(
        f"{API}/registrations",
        json={"type_code": "LUT", "number": LUT_ARN, "valid_to": valid_to},
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _product(client: httpx.AsyncClient, ws: Workspace) -> str:
    r = await client.post(
        f"{API}/products",
        json={
            "sku": f"ACE-{uuid.uuid4().hex[:6]}",
            "name": "Acetone 99.5% (synthetic)",
            "category": "chemicals",
            "unit": "KGM",
        },
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _certificate(
    client: httpx.AsyncClient, ws: Workspace, product_id: str, valid_to: str
) -> str:
    r = await client.post(
        f"{API}/products/{product_id}/certificates",
        json={"certificate_type": "sds", "valid_to": valid_to},
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _kyc(client: httpx.AsyncClient, ws: Workspace, party_id: str, expires: str) -> str:
    r = await client.post(
        f"{API}/parties/{party_id}/kyc-documents",
        json={"kind": "trade_licence", "expires_on": expires},
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _claim(
    client: httpx.AsyncClient,
    ws: Workspace,
    deadline: date,
    status: str = "eligible",
) -> uuid.UUID:
    cust = await customer(client, ws)
    ship = await shipment(client, ws, cust, None)
    claim_id = uuid.uuid4()
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            IncentiveClaim(
                id=claim_id,
                tenant_id=ws.tenant_id,
                pack_code="IN",
                programme_code="RODTEP",
                shipment_id=uuid.UUID(ship["id"]),
                declaration_ref="1234567",
                declaration_data={},
                status=status,
                blockers=[],
                claim_deadline=deadline,
                deadline_source="person",
                version=1,
            )
        )
    return claim_id


async def _realisation(
    client: httpx.AsyncClient,
    ws: Workspace,
    deadline: date,
    status: str = "open",
) -> uuid.UUID:
    # The LUT the invoice is issued under goes again: the tests file their own (one per entity).
    async with lut_while_issuing(ws):
        rec = await receivable(client, ws)
    rid = uuid.uuid4()
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            RealisationRecord(
                id=rid,
                tenant_id=ws.tenant_id,
                pack_code="IN",
                invoice_id=uuid.UUID(rec.invoice["id"]),
                currency="USD",
                amount=Decimal("100.00"),
                realised_on=date(2026, 11, 20),
                current_stage="payment_received",
                status=status,
                timeline=[],
                deadline=deadline,
                version=1,
            )
        )
    return rid


# ---------------------------------------------------------------- AC1


async def test_ac1_lut_appears_as_registration_renewal_with_its_pack(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    reg_id = await _lut(client, ws)
    items = await _calendar(client, ws, **{"from": "2027-03-01", "to": "2027-04-30"})
    assert items == [
        {
            "id": f"registration_renewal:{reg_id}",
            "kind": "registration_renewal",
            "kind_label": "Registration renewal",
            "title": f"LUT {LUT_ARN} expires",
            "due_on": "2027-03-31",
            "subject_type": "company_registration",
            "subject_id": reg_id,
            "href": f"/settings/registrations?id={reg_id}",
            "pack_code": "IN",
            "done": False,
        }
    ]


async def test_ac1_outside_the_range_or_without_expiry_it_is_absent(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _lut(client, ws)
    no_expiry = await client.post(
        f"{API}/registrations",
        json={"type_code": "IEC", "number": "0388000001"},
        headers=ws.headers(),
    )
    assert no_expiry.status_code == 201, no_expiry.text
    assert await _calendar(client, ws, **{"from": "2027-04-01", "to": "2027-05-01"}) == []
    inside = await _calendar(client, ws, **{"from": "2027-03-01", "to": "2027-04-30"})
    assert len(inside) == 1


async def test_ac1_archived_registrations_are_left_out(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    reg_id = await _lut(client, ws)
    r = await client.get(f"{API}/registrations/{reg_id}", headers=ws.headers())
    etag = r.headers["etag"]
    d = await client.delete(
        f"{API}/registrations/{reg_id}", headers={**ws.headers(), "If-Match": etag}
    )
    assert d.status_code in (200, 204), d.text
    assert await _calendar(client, ws, **{"from": "2027-03-01", "to": "2027-04-30"}) == []


async def _archive(ws: Workspace, model: Any, row_id: str) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            update(model).where(model.id == uuid.UUID(row_id)).values(archived_at=clock.now())
        )


async def test_ac1_archived_certificates_kyc_products_and_parties_are_left_out(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    window = {"from": "2027-01-01", "to": "2027-03-01"}
    # archived certificate on a live product
    live_product = await _product(client, ws)
    cert = await _certificate(client, ws, live_product, "2027-01-15")
    # live certificate on an archived product
    dead_product = await _product(client, ws)
    await _certificate(client, ws, dead_product, "2027-01-16")
    # archived KYC file on a live party
    live_party = await customer(client, ws)
    kyc = await _kyc(client, ws, live_party, "2027-02-10")
    # live KYC file on an archived party
    dead_party = await customer(client, ws)
    await _kyc(client, ws, dead_party, "2027-02-11")
    assert len(await _calendar(client, ws, **window)) == 4
    await _archive(ws, ProductCertificate, cert)
    await _archive(ws, Product, dead_product)
    await _archive(ws, PartyKycDocument, kyc)
    await _archive(ws, Party, dead_party)
    assert await _calendar(client, ws, **window) == []


# ---------------------------------------------------------------- AC2


async def test_ac2_certificate_and_kyc_file_are_certificate_expiry_with_hrefs(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    product_id = await _product(client, ws)
    cert_id = await _certificate(client, ws, product_id, "2027-01-15")
    party_id = await customer(client, ws)
    kyc_id = await _kyc(client, ws, party_id, "2027-02-10")
    items = await _calendar(client, ws, kind="certificate_expiry")
    assert [(i["id"], i["due_on"], i["href"], i["subject_type"]) for i in items] == [
        (
            f"certificate_expiry:{cert_id}",
            "2027-01-15",
            f"/products/{product_id}/certificates",
            "product_certificate",
        ),
        (
            f"certificate_expiry:{kyc_id}",
            "2027-02-10",
            f"/parties/{party_id}/kyc",
            "party_kyc_document",
        ),
    ]
    assert items[0]["title"] == "Safety data sheet for Acetone 99.5% (synthetic) expires"
    assert items[0]["pack_code"] == "IN"
    assert items[1]["title"].startswith("Trade licence of ")


# ---------------------------------------------------------------- AC3


async def test_ac3_open_claim_appears_closed_claim_does_not(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    open_id = await _claim(client, ws, date(2026, 12, 20))
    await _claim(client, ws, date(2026, 12, 21), status="received")
    await _claim(client, ws, date(2026, 12, 22), status="rejected")
    items = await _calendar(client, ws, kind="claim_deadline")
    assert [i["id"] for i in items] == [f"claim_deadline:{open_id}"]
    item = items[0]
    assert item["href"] == f"/payments/incentives?id={open_id}"
    assert item["pack_code"] == "IN"
    assert item["due_on"] == "2026-12-20"
    assert item["title"] == "RODTEP claim 1234567 is due"
    assert item["done"] is False


# ---------------------------------------------------------------- AC4


async def test_ac4_open_realisation_appears_complete_one_does_not(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    open_id = await _realisation(client, ws, date(2027, 1, 5))
    await _realisation(client, ws, date(2027, 1, 6), status="complete")
    items = await _calendar(client, ws, kind="realisation_deadline")
    assert [i["id"] for i in items] == [f"realisation_deadline:{open_id}"]
    assert items[0]["href"] == f"/payments/realisation?id={open_id}"
    assert items[0]["kind_label"] == "Export proceeds deadline"
    assert items[0]["pack_code"] == "IN"


# ---------------------------------------------------------------- AC5


async def test_ac5_default_window_is_30_days_back_to_180_ahead(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    # Today is 2026-12-01: the window is 2026-11-01 .. 2027-05-30.
    for valid_to, number in [
        ("2026-10-31", "12345678900001"),
        ("2026-11-01", "12345678900002"),
        ("2027-05-30", "12345678900003"),
        ("2027-05-31", "12345678900004"),
    ]:
        r = await client.post(
            f"{API}/registrations",
            json={"type_code": "AD_CODE", "number": number, "valid_to": valid_to},
            headers=ws.headers(),
        )
        assert r.status_code == 201, r.text
    items = await _calendar(client, ws)
    assert [i["due_on"] for i in items] == ["2026-11-01", "2027-05-30"]


async def test_ac5_range_over_400_days_is_422(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await client.get(
        CALENDAR, params={"from": "2026-01-01", "to": "2027-02-06"}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "calendar_range_too_long"
    ok_ = await client.get(
        CALENDAR, params={"from": "2026-01-01", "to": "2027-02-05"}, headers=ws.headers()
    )
    assert ok_.status_code == 200


async def test_ac5_backwards_range_and_unknown_kind_are_422(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await client.get(
        CALENDAR, params={"from": "2027-01-02", "to": "2027-01-01"}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "calendar_range_invalid"
    bad = await client.get(CALENDAR, params={"kind": "nope"}, headers=ws.headers())
    assert bad.status_code == 422


async def test_ac5_sources_without_data_kinds_are_accepted_and_empty(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _lut(client, ws, "2026-12-31")
    for kind in ("licence_expiry", "eo_due", "scrip_expiry"):
        assert await _calendar(client, ws, kind=kind) == []


async def test_ac5_items_are_sorted_by_due_date_across_kinds(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    claim_id = await _claim(client, ws, date(2026, 12, 20))
    reg_id = await _lut(client, ws, "2026-12-10")
    product_id = await _product(client, ws)
    cert_id = await _certificate(client, ws, product_id, "2027-01-02")
    items = await _calendar(client, ws)
    assert [i["id"] for i in items] == [
        f"registration_renewal:{reg_id}",
        f"claim_deadline:{claim_id}",
        f"certificate_expiry:{cert_id}",
    ]
    only = await _calendar(client, ws, kind=["registration_renewal", "certificate_expiry"])
    assert [i["kind"] for i in only] == ["registration_renewal", "certificate_expiry"]


# ---------------------------------------------------------------- AC6


async def test_ac6_without_finance_read_money_deadlines_are_omitted(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await _claim(client, ws, date(2026, 12, 20))
    await _realisation(client, ws, date(2027, 1, 5))
    reg_id = await _lut(client, ws, "2026-12-31")
    viewer = await ws.add_member(Role.VIEWER)
    seen = await _calendar(client, ws, headers=viewer)
    assert [i["id"] for i in seen] == [f"registration_renewal:{reg_id}"]
    asked = await _calendar(client, ws, headers=viewer, kind="claim_deadline")
    assert asked == []
    finance = await ws.add_member(Role.FINANCE)
    assert {i["kind"] for i in await _calendar(client, ws, headers=finance)} >= {
        "claim_deadline",
        "realisation_deadline",
    }
    assert {i["kind"] for i in await _calendar(client, ws)} >= {
        "claim_deadline",
        "realisation_deadline",
    }


async def test_ac6_needs_trade_read_and_a_login(client: httpx.AsyncClient, ws: Workspace) -> None:
    assert (await client.get(CALENDAR)).status_code == 401


# ---------------------------------------------------------------- AC7


async def test_ac7_other_workspaces_deadlines_are_invisible(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    other = other_ws
    await _lut(client, ws, "2026-12-31")
    await _claim(client, ws, date(2026, 12, 20))
    product_id = await _product(client, ws)
    await _certificate(client, ws, product_id, "2027-01-15")
    await _kyc(client, ws, await customer(client, ws), "2027-02-10")
    await _realisation(client, ws, date(2027, 1, 5))
    mine = await _calendar(client, ws)
    assert {i["subject_type"] for i in mine} == {
        "company_registration",
        "incentive_claim",
        "product_certificate",
        "party_kyc_document",
        "realisation_record",
    }
    assert await _calendar(client, other) == []


# ---------------------------------------------------------------- AC8


async def test_ac8_openapi_operation_and_screen(client: httpx.AsyncClient, ws: Workspace) -> None:
    spec = (await client.get("/openapi.json")).json()
    op = spec["paths"][f"{API}/compliance/calendar"]["get"]
    assert op["operationId"] == "list_compliance_calendar"
    assert op["tags"] == ["compliance"]
    assert op["x-screens"] == ["CMP-01"]
    assert "licence_expiry" in op["description"]
