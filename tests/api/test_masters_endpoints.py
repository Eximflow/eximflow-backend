"""masters-ext endpoints without a database (ADRs 0130-0132): permissions, parameter passing,
the 202 of a held confirmation, and the entity header."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from app.api.deps import (
    _entity_header,
    get_credit_service,
    get_current_user,
    get_entity_service,
    get_location_service,
    get_party_kyc_service,
    get_party_merge_service,
    get_sales_order_service,
)
from app.core.constants import Role
from app.core.exceptions import BadRequestError
from app.core.masters_constants import (
    CreditHoldReason,
    CreditHoldStatus,
    ExposureStatus,
    KycStatus,
    MergeFieldChoice,
    PartyKycStatus,
)
from app.core.permissions import permissions_for
from app.schemas.auth import CurrentUser
from app.schemas.credit import CreditHoldRead, ExposureRead
from app.schemas.entity import GroupSummary
from app.schemas.orders import SalesOrderDetail
from app.schemas.pagination import Page
from app.schemas.party_kyc import PartyKycRead

API = "/api/v1"
NOW = datetime(2026, 12, 2, tzinfo=UTC)


def as_role(app: FastAPI, role: Role) -> None:
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        membership_id=uuid.uuid4(),
        role=role,
        email="someone@example.test",
        permissions=permissions_for(role),
    )


def _detail(status: str, hold: CreditHoldStatus | None) -> SalesOrderDetail:
    data: dict[str, Any] = {
        "id": uuid.uuid4(),
        "ref": "SO/26-27/0001",
        "trade_direction": "export",
        "currency": "USD",
        "minor_units": 2,
        "incoterm": "FOB",
        "incoterm_place": "Nhava Sheva",
        "payment_terms": None,
        "notes": None,
        "freight_amount": None,
        "insurance_amount": None,
        "insurance_rate_pct": None,
        "insurance_cover_pct": Decimal(110),
        "discount_pct": None,
        "discount_amount": None,
        "pricing_status": "complete",
        "pricing_missing": [],
        "subtotal_amount": Decimal(1),
        "discount_total": Decimal(0),
        "goods_amount": Decimal(1),
        "insurance_total": None,
        "total_amount": Decimal(1),
        "version": 1,
        "created_at": NOW,
        "updated_at": NOW,
        "status": status,
        "customer_id": uuid.uuid4(),
        "quotation_id": None,
        "requirement_id": None,
        "customer_po_number": None,
        "customer_po_date": None,
        "pi_number": None,
        "pi_date": None,
        "payment_method": None,
        "advance_pct": None,
        "advance_amount": None,
        "latest_ship_date": None,
        "partial_shipment_allowed": None,
        "transhipment_allowed": None,
        "confirmed_at": None,
        "status_reason": None,
        "lines": [],
        "purchase_orders": [],
    }
    if hold is not None:
        data["credit_hold"] = CreditHoldRead(
            id=uuid.uuid4(),
            status=hold,
            reason=CreditHoldReason.OVER_LIMIT,
            currency="INR",
            requested_by=None,
            requested_at=NOW,
            decided_by=None,
            decided_at=None,
            decision_note=None,
        )
    return SalesOrderDetail.model_validate(data)


class FakeOrders:
    def __init__(self, result: SalesOrderDetail) -> None:
        self.result = result

    async def transition(self, *_: Any, **__: Any) -> SalesOrderDetail:
        return self.result

    async def decide_credit(self, *_: Any, **__: Any) -> SalesOrderDetail:
        return self.result


@pytest.mark.parametrize(
    ("status", "hold", "code"),
    [
        ("draft", CreditHoldStatus.PENDING, 202),
        ("confirmed", None, 200),
        ("draft", CreditHoldStatus.REJECTED, 200),
    ],
)
async def test_a_held_confirmation_answers_202(
    app: FastAPI,
    client: httpx.AsyncClient,
    status: str,
    hold: CreditHoldStatus | None,
    code: int,
) -> None:
    as_role(app, Role.SALES)
    app.dependency_overrides[get_sales_order_service] = lambda: FakeOrders(_detail(status, hold))
    r = await client.post(
        f"{API}/orders/sales-orders/{uuid.uuid4()}/transitions", json={"to": "confirmed"}
    )
    assert r.status_code == code


async def test_credit_approval_needs_approvals_decide(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    app.dependency_overrides[get_sales_order_service] = lambda: FakeOrders(
        _detail("confirmed", None)
    )
    url = f"{API}/orders/sales-orders/{uuid.uuid4()}/credit-approval"
    as_role(app, Role.VIEWER)
    assert (await client.post(url, json={"decision": "approve"})).status_code == 403
    as_role(app, Role.FINANCE)
    assert (await client.post(url, json={"decision": "approve"})).status_code == 200
    assert (await client.post(url, json={"decision": "maybe"})).status_code == 422


class FakeCredit:
    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, uuid.UUID | None]] = []

    async def exposure(
        self, party_id: uuid.UUID, *, order_id: uuid.UUID | None = None
    ) -> ExposureRead:
        self.calls.append((party_id, order_id))
        return ExposureRead(
            party_id=party_id,
            base_currency="INR",
            as_of=date(2026, 12, 2),
            open_orders=[],
            shipped_not_invoiced=[],
            unpaid_invoices=[],
            total=Decimal(0),
            limits=[],
            status=ExposureStatus.NO_LIMIT,
        )


@pytest.mark.parametrize(
    ("role", "code"), [(Role.VIEWER, 403), (Role.SALES, 200), (Role.FINANCE, 200)]
)
async def test_exposure_is_for_finance_and_approvers(
    app: FastAPI, client: httpx.AsyncClient, role: Role, code: int
) -> None:
    as_role(app, role)
    credit = FakeCredit()
    app.dependency_overrides[get_credit_service] = lambda: credit
    party_id, order_id = uuid.uuid4(), uuid.uuid4()
    url = f"{API}/parties/{party_id}/exposure"
    assert (await client.get(url)).status_code == code
    assert (await client.get(url, params={"order_id": str(order_id)})).status_code == code
    assert credit.calls == ([(party_id, None), (party_id, order_id)] if code == 200 else [])


async def test_only_finance_writes_credit_limits(app: FastAPI, client: httpx.AsyncClient) -> None:
    as_role(app, Role.SALES)
    app.dependency_overrides[get_credit_service] = FakeCredit
    body = {"amount": "10", "currency": "USD"}
    assert (
        await client.post(f"{API}/parties/{uuid.uuid4()}/credit-limits", json=body)
    ).status_code == 403


class FakeEntities:
    async def group_summary(self) -> GroupSummary:
        return GroupSummary(
            base_currency="INR", as_of=date(2026, 12, 2), entities=[], consolidated=[]
        )


@pytest.mark.parametrize(("role", "code"), [(Role.SALES, 403), (Role.FINANCE, 200)])
async def test_group_summary_needs_finance(
    app: FastAPI, client: httpx.AsyncClient, role: Role, code: int
) -> None:
    as_role(app, role)
    app.dependency_overrides[get_entity_service] = FakeEntities
    assert (await client.get(f"{API}/entities/group-summary")).status_code == code


async def test_writing_entities_and_locations_needs_settings(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    as_role(app, Role.OPERATIONS)
    app.dependency_overrides[get_entity_service] = FakeEntities
    app.dependency_overrides[get_location_service] = FakeEntities
    entity = {"code": "X", "legal_name": "x", "country": "DE", "base_currency": "EUR"}
    assert (await client.post(f"{API}/entities", json=entity)).status_code == 403
    location = {
        "code": "X",
        "name": "x",
        "kind": "plant",
        "line1": "x",
        "city": "x",
        "country": "DE",
    }
    assert (await client.post(f"{API}/locations", json=location)).status_code == 403
    members = f"{API}/workspace/members/{uuid.uuid4()}/entities"
    assert (await client.put(members, json={"entity_ids": None})).status_code == 403


class FakeKyc:
    def __init__(self) -> None:
        self.kw: dict[str, Any] = {}

    async def list(self, **kw: Any) -> Page[Any]:
        self.kw = kw
        return Page(items=[], next_cursor=None)

    async def for_party(self, party_id: uuid.UUID, **_: Any) -> PartyKycRead:
        return PartyKycRead(
            party_id=party_id, kyc_status=PartyKycStatus.NONE, kyc_status_label="", items=[]
        )


async def test_kyc_list_passes_filters_and_viewers_read(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    as_role(app, Role.VIEWER)
    fake = FakeKyc()
    app.dependency_overrides[get_party_kyc_service] = lambda: fake
    party = uuid.uuid4()
    r = await client.get(
        f"{API}/kyc-documents", params={"status": "expiring", "party_id": str(party)}
    )
    assert r.status_code == 200
    assert fake.kw["status"] is KycStatus.EXPIRING
    assert fake.kw["party_id"] == party
    assert (await client.get(f"{API}/parties/{party}/kyc-documents")).status_code == 200
    assert (
        await client.post(f"{API}/parties/{party}/kyc-documents", json={"kind": "other"})
    ).status_code == 403


class FakeMerge:
    def __init__(self) -> None:
        self.fields: dict[str, MergeFieldChoice] = {}

    async def preview(self, *_: Any, fields: dict[str, MergeFieldChoice]) -> Any:
        self.fields = fields
        raise BadRequestError("stop here")


async def test_merge_preview_passes_field_choices(app: FastAPI, client: httpx.AsyncClient) -> None:
    as_role(app, Role.ADMIN)
    fake = FakeMerge()
    app.dependency_overrides[get_party_merge_service] = lambda: fake
    r = await client.get(
        f"{API}/parties/{uuid.uuid4()}/merge-preview",
        params=[("into_party_id", str(uuid.uuid4())), ("take_from_duplicate", "website")],
    )
    assert r.status_code == 400
    assert fake.fields == {"website": MergeFieldChoice.SOURCE}
    as_role(app, Role.VIEWER)
    r = await client.post(
        f"{API}/parties/{uuid.uuid4()}/merge", json={"into_party_id": str(uuid.uuid4())}
    )
    assert r.status_code == 403


def _request(headers: dict[str, str]) -> Request:
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def test_the_entity_header() -> None:
    entity = uuid.uuid4()
    assert _entity_header(_request({})) is None
    assert _entity_header(_request({"X-Entity-Id": " "})) is None
    assert _entity_header(_request({"X-Entity-Id": str(entity)})) == entity
    with pytest.raises(BadRequestError):
        _entity_header(_request({"X-Entity-Id": "not-an-id"}))
