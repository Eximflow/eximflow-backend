"""Deadlines calendar (CAL-01, #41) against real Postgres: every source, filters, ranges,
finance visibility, tenant isolation, statement budget and the OpenAPI contract."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.letter_of_credit import LetterOfCredit
from app.models.party import Party
from app.models.party_kyc import PartyKycDocument
from app.models.payments import Invoice, RealisationRecord
from app.models.product import Product
from app.models.quality import ProductCertificate
from app.models.shipment import Shipment
from app.models.shipment_execution import TransportDocument
from tests.integration.conftest import Workspace
from tests.integration.payments import support as pay
from tests.integration.rules.helpers import create_lc
from tests.integration.shipments.conftest import add_booking, make_shipment, task_body
from tests.integration.test_query_counts import counting
from tests.rules.samples import MT700_FULL

URL = "/api/v1/calendar"
START = datetime(2031, 3, 1, tzinfo=UTC)
END = START + timedelta(days=31)
LATER = END + timedelta(days=60)
BEYOND = (LATER, LATER + timedelta(days=31))


def at(day: int, hour: int = 0, month: int = 3) -> datetime:
    return datetime(2031, month, day, hour, tzinfo=UTC)


def iso(value: datetime) -> str:
    return value.isoformat()


def ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def fetch(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    start: datetime = START,
    end: datetime = END,
    kinds: list[str] | None = None,
) -> list[dict[str, Any]]:
    params: list[tuple[str, str]] = [("from", iso(start)), ("to", iso(end))]
    params += [("kind", k) for k in kinds or []]
    r = await client.get(URL, params=params, headers=headers)
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


def of_kind(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [i for i in items if i["kind"] == kind]


async def shipment_with_dates(
    client: httpx.AsyncClient, ws: Workspace, **booking: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    s = await make_shipment(client, ws)
    fields = {
        k: iso(v) if isinstance(v, datetime) and k != "etd" else v for k, v in booking.items()
    }
    b = await add_booking(client, ws, s["id"], **fields)
    return s, b


async def set_invoice_due(ws: Workspace, invoice_id: str, due: date) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Invoice)
            .where(Invoice.id == uuid.UUID(invoice_id))
            .values(due_date=due, issue_date=due - timedelta(days=30))
        )


async def lc_for(
    client: httpx.AsyncClient,
    ws: Workspace,
    shipment_id: str,
    *,
    expiry: date,
    shipped_on: date | None,
    presentation_days: int = 21,
    status: str | None = None,
) -> dict[str, Any]:
    number = f"LC-SYN-{uuid.uuid4().hex[:8].upper()}"
    lc = await create_lc(client, ws, MT700_FULL.replace("LC-SYN-2026-0042", number))
    async with tenant_session(ctx(ws), ws.sessions) as s:
        values: dict[str, Any] = {
            "shipment_id": uuid.UUID(shipment_id),
            "expiry_date": expiry,
            "presentation_days": presentation_days,
        }
        if status:
            values["status"] = status
        await s.execute(
            update(LetterOfCredit).where(LetterOfCredit.id == uuid.UUID(lc["id"])).values(**values)
        )
        if shipped_on is not None:
            s.add(
                TransportDocument(
                    tenant_id=ws.tenant_id,
                    shipment_id=uuid.UUID(shipment_id),
                    document_type_code="BL",
                    on_board_date=shipped_on,
                    draft_received_at=datetime(2031, 1, 1, tzinfo=UTC),
                )
            )
    return {**lc, "lc_number": number}


# ---------------------------------------------------------------- AC1


async def test_ac1_current_booking_cutoffs_become_cutoff_events(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s, b = await shipment_with_dates(
        client,
        ws,
        etd=at(20),
        eta=at(30),
        si_cutoff=at(10, 9),
        vgm_cutoff=at(11, 9),
        dg_cutoff=at(12, 9),
        cy_cutoff=at(13, 9),
        doc_cutoff=at(14, 9),
    )
    items = of_kind(await fetch(client, ws.headers()), "cutoff")
    assert [i["id"] for i in items] == [
        f"cutoff:si:{b['id']}",
        f"cutoff:vgm:{b['id']}",
        f"cutoff:dg:{b['id']}",
        f"cutoff:cy:{b['id']}",
        f"cutoff:doc:{b['id']}",
    ]
    assert [i["label"] for i in items] == [
        "SI cut-off",
        "VGM cut-off",
        "DG cut-off",
        "CY cut-off",
        "Doc cut-off",
    ]
    first = items[0]
    assert first["at"].startswith("2031-03-10T09:00:00")
    assert first["all_day"] is False
    assert first["time_zone"] == "Asia/Kolkata"  # port of loading INNSA
    assert first["subject_type"] == "shipment"
    assert first["subject_id"] == s["id"]
    assert first["ref"] == s["ref"]
    assert first["detail"] == "Synthetic Buyer GmbH"
    assert first["done"] is False


async def test_ac1_only_non_null_cutoffs_and_only_in_range(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    _, b = await shipment_with_dates(
        client, ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9), vgm_cutoff=at(19, 9)
    )
    narrow = await fetch(client, ws.headers(), at(1), at(12), ["cutoff"])
    assert [i["id"] for i in narrow] == [f"cutoff:si:{b['id']}"]
    wide = await fetch(client, ws.headers(), kinds=["cutoff"])
    assert len(wide) == 3  # si, vgm and the default cy cut-off of the booking helper


async def test_ac1_cancelled_shipment_has_no_events(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s, _ = await shipment_with_dates(
        client, ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9), vgm_cutoff=at(11, 9)
    )
    async with tenant_session(ctx(ws), ws.sessions) as session:
        await session.execute(
            update(Shipment)
            .where(Shipment.id == uuid.UUID(s["id"]))
            .values(status="cancelled", cancel_reason="synthetic")
        )
    assert await fetch(client, ws.headers()) == []


# ---------------------------------------------------------------- AC2


async def test_ac2_etd_and_eta(client: httpx.AsyncClient, ws: Workspace) -> None:
    s, _ = await shipment_with_dates(
        client, ws, etd=at(20, 6), eta=at(28, 6), si_cutoff=None, vgm_cutoff=None, cy_cutoff=None
    )
    items = await fetch(client, ws.headers(), kinds=["etd", "eta"])
    assert [(i["kind"], i["label"], i["at"][:13]) for i in items] == [
        ("etd", "ETD", "2031-03-20T06"),
        ("eta", "ETA", "2031-03-28T06"),
    ]
    assert {i["id"] for i in items} == {f"etd:{s['id']}", f"eta:{s['id']}"}
    assert all(i["all_day"] is False and i["time_zone"] is None for i in items)
    assert await fetch(client, ws.headers(), *BEYOND, kinds=["etd", "eta"]) == []


async def test_ac2_lc_expiry_and_presentation(client: httpx.AsyncClient, ws: Workspace) -> None:
    a = await make_shipment(client, ws)
    lc_a = await lc_for(
        client,
        ws,
        a["id"],
        expiry=date(2031, 3, 20),
        shipped_on=date(2031, 3, 1),
        presentation_days=10,
    )
    b = await make_shipment(client, ws)
    lc_b = await lc_for(
        client,
        ws,
        b["id"],
        expiry=date(2031, 3, 15),
        shipped_on=date(2031, 3, 10),
        presentation_days=21,
    )
    no_bl = await make_shipment(client, ws)
    await lc_for(client, ws, no_bl["id"], expiry=date(2032, 1, 1), shipped_on=None)

    items = await fetch(client, ws.headers(), kinds=["lc_expiry", "lc_presentation"])
    by = {(i["kind"], i["ref"]): i for i in items}
    assert set(by) == {
        ("lc_expiry", lc_a["lc_number"]),
        ("lc_expiry", lc_b["lc_number"]),
        ("lc_presentation", lc_a["lc_number"]),  # 1 Mar + 10 days
        ("lc_presentation", lc_b["lc_number"]),  # 10 Mar + 21 days, capped at expiry 15 Mar
    }
    expiry = by[("lc_expiry", lc_a["lc_number"])]
    assert expiry["at"].startswith("2031-03-20T00:00:00")
    assert expiry["all_day"] is True
    assert expiry["time_zone"] is None
    assert expiry["subject_type"] == "letter_of_credit"
    assert expiry["subject_id"] == lc_a["id"]
    assert expiry["id"] == f"lc_expiry:{lc_a['id']}"
    assert expiry["label"] == "LC expiry"
    assert by[("lc_presentation", lc_a["lc_number"])]["at"].startswith("2031-03-11T00:00:00")
    assert by[("lc_presentation", lc_b["lc_number"])]["at"].startswith("2031-03-15T00:00:00")
    assert await fetch(client, ws.headers(), *BEYOND, kinds=["lc_expiry", "lc_presentation"]) == []


async def test_ac2_ended_lc_is_not_listed(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await make_shipment(client, ws)
    await lc_for(
        client, ws, s["id"], expiry=date(2031, 3, 20), shipped_on=date(2031, 3, 1), status="closed"
    )
    assert await fetch(client, ws.headers(), kinds=["lc_expiry", "lc_presentation"]) == []


async def test_ac2_payment_due_open_and_partially_paid_commercial_only(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    open_inv = (await pay.receivable(client, ws)).invoice
    other = (await pay.receivable(client, ws)).invoice
    await set_invoice_due(ws, open_inv["id"], date(2031, 3, 15))
    await set_invoice_due(ws, other["id"], date(2031, 6, 15))
    items = await fetch(client, ws.headers(), kinds=["payment_due"])
    assert len(items) == 1
    item = items[0]
    assert item["id"] == f"payment_due:{open_inv['id']}"
    assert item["subject_type"] == "invoice"
    assert item["subject_id"] == open_inv["id"]
    assert item["ref"] == open_inv["ref"]
    assert item["at"].startswith("2031-03-15T00:00:00")
    assert item["all_day"] is True
    assert item["label"] == "Payment due"
    assert item["detail"]
    assert item["detail"].startswith("Rhein Chemie Synthetic GmbH")
    # a paid invoice is no longer a deadline
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Invoice)
            .where(Invoice.id == uuid.UUID(open_inv["id"]))
            .values(
                status="paid", settled_amount=Invoice.total_amount, outstanding_amount=Decimal(0)
            )
        )
    assert await fetch(client, ws.headers(), kinds=["payment_due"]) == []


async def test_ac2_realisation_due(client: httpx.AsyncClient, ws: Workspace) -> None:
    inv = (await pay.receivable(client, ws)).invoice
    async with tenant_session(ctx(ws), ws.sessions) as s:
        for status, deadline in (("open", date(2031, 3, 18)), ("complete", date(2031, 3, 19))):
            s.add(
                RealisationRecord(
                    tenant_id=ws.tenant_id,
                    pack_code="IN",
                    invoice_id=uuid.UUID(inv["id"]),
                    currency="USD",
                    amount=Decimal("100"),
                    realised_on=date(2031, 2, 1),
                    current_stage="proceeds",
                    status=status,
                    deadline=deadline,
                )
            )
    items = await fetch(client, ws.headers(), kinds=["realisation_due"])
    assert len(items) == 1  # the completed one is not a deadline
    item = items[0]
    assert item["label"] == "Realisation due"
    assert item["subject_type"] == "realisation"
    assert item["id"] == f"realisation_due:{item['subject_id']}"
    assert item["ref"] == inv["ref"]
    assert item["at"].startswith("2031-03-18T00:00:00")
    assert await fetch(client, ws.headers(), *BEYOND, kinds=["realisation_due"]) == []


async def test_ac2_certificate_and_kyc_expiry(client: httpx.AsyncClient, ws: Workspace) -> None:
    product_id = uuid.UUID(await pay.product(client, ws))
    party_id = uuid.UUID(await pay.customer(client, ws))
    async with tenant_session(ctx(ws), ws.sessions) as s:
        cert = ProductCertificate(
            tenant_id=ws.tenant_id,
            product_id=product_id,
            certificate_type="iso",
            name="ISO 9001:2015",
            valid_to=date(2031, 3, 25),
        )
        archived = ProductCertificate(
            tenant_id=ws.tenant_id,
            product_id=product_id,
            certificate_type="halal",
            name="Halal",
            valid_to=date(2031, 3, 26),
            archived_at=datetime(2031, 1, 1, tzinfo=UTC),
        )
        kyc = PartyKycDocument(
            tenant_id=ws.tenant_id,
            party_id=party_id,
            kind="trade_licence",
            title="Trade licence 2031",
            expires_on=date(2031, 3, 27),
        )
        s.add_all([cert, archived, kyc])
        await s.flush()
        cert_id, kyc_id = cert.id, kyc.id
    items = await fetch(client, ws.headers(), kinds=["certificate_expiry"])
    assert [i["id"] for i in items] == [
        f"certificate_expiry:product:{cert_id}",
        f"certificate_expiry:kyc:{kyc_id}",
    ]
    product, party = items
    assert product["subject_type"] == "product"
    assert product["subject_id"] == str(product_id)
    assert product["ref"] == "Acetone (synthetic)"
    assert product["detail"] == "ISO 9001:2015"
    assert party["subject_type"] == "party"
    assert party["subject_id"] == str(party_id)
    assert party["detail"] == "Trade licence 2031"
    assert all(i["label"] == "Certificate expiry" and i["all_day"] for i in items)
    assert await fetch(client, ws.headers(), *BEYOND, kinds=["certificate_expiry"]) == []


async def test_ac2_task_due_with_the_record_reference(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    r = await client.post(
        "/api/v1/tasks",
        json=task_body(s["id"], title="Send the docs", due_at=iso(at(12, 14))),
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    done = await client.post(
        "/api/v1/tasks",
        json=task_body(s["id"], title="Done already", due_at=iso(at(13, 14))),
        headers=ws.headers(),
    )
    assert done.status_code == 201
    closed = await client.patch(
        f"/api/v1/tasks/{done.json()['id']}",
        json={"status": "done"},
        headers={**ws.headers(), "If-Match": f'W/"{done.json()["version"]}"'},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "done"
    items = await fetch(client, ws.headers(), kinds=["task_due"])
    titles = {i["detail"]: i for i in items}
    assert "Send the docs" in titles
    item = titles["Send the docs"]
    assert item["id"] == f"task_due:{r.json()['id']}"
    assert item["label"] == "Task due"
    assert item["subject_type"] == "task"
    assert item["subject_id"] == r.json()["id"]
    assert item["ref"] == s["ref"]
    assert item["all_day"] is False
    assert item["at"].startswith("2031-03-12T14:00:00")
    assert "Done already" not in titles
    assert await fetch(client, ws.headers(), *BEYOND, kinds=["task_due"]) == []


async def test_licence_expiry_is_accepted_and_empty(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await shipment_with_dates(client, ws, etd=at(20), eta=at(28))
    assert await fetch(client, ws.headers(), kinds=["licence_expiry"]) == []


async def test_events_are_sorted_by_time_then_kind(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await shipment_with_dates(
        client, ws, etd=at(20), eta=at(28), si_cutoff=at(20), vgm_cutoff=at(5)
    )
    items = await fetch(client, ws.headers())
    keys = [(i["at"], i["kind"]) for i in items]
    assert keys == sorted(keys)
    assert len(items) >= 4


# ---------------------------------------------------------------- AC3, AC4


async def test_ac3_kind_filter_is_repeatable_and_unknown_kind_is_422(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await shipment_with_dates(client, ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9))
    some = await fetch(client, ws.headers(), kinds=["etd", "eta"])
    assert {i["kind"] for i in some} == {"etd", "eta"}
    only = await fetch(client, ws.headers(), kinds=["eta"])
    assert {i["kind"] for i in only} == {"eta"}
    r = await client.get(
        URL,
        params=[("from", iso(START)), ("to", iso(END)), ("kind", "holiday")],
        headers=ws.headers(),
    )
    assert r.status_code == 422


async def test_ac4_range_over_93_days_is_422(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await client.get(
        URL,
        params={"from": iso(START), "to": iso(START + timedelta(days=94))},
        headers=ws.headers(),
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "calendar_range_too_long"
    ok = await client.get(
        URL,
        params={"from": iso(START), "to": iso(START + timedelta(days=93))},
        headers=ws.headers(),
    )
    assert ok.status_code == 200


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(days=-1)])
async def test_ac4_to_not_after_from_is_422(
    client: httpx.AsyncClient, ws: Workspace, delta: timedelta
) -> None:
    r = await client.get(
        URL, params={"from": iso(START), "to": iso(START + delta)}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "calendar_range_invalid"


async def test_range_is_from_inclusive_to_exclusive(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await shipment_with_dates(
        client, ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9), vgm_cutoff=None, cy_cutoff=None
    )
    assert len(await fetch(client, ws.headers(), at(10, 9), at(10, 10), ["cutoff"])) == 1
    assert await fetch(client, ws.headers(), at(10, 8), at(10, 9), ["cutoff"]) == []


# ---------------------------------------------------------------- AC5


async def test_ac5_viewer_without_finance_read_gets_no_money_deadlines(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    inv = (await pay.receivable(client, ws)).invoice
    await set_invoice_due(ws, inv["id"], date(2031, 3, 15))
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            RealisationRecord(
                tenant_id=ws.tenant_id,
                pack_code="IN",
                invoice_id=uuid.UUID(inv["id"]),
                currency="USD",
                amount=Decimal("100"),
                realised_on=date(2031, 2, 1),
                current_stage="proceeds",
                status="open",
                deadline=date(2031, 3, 18),
            )
        )
    await shipment_with_dates(client, ws, etd=at(20), eta=at(28))
    chase = await client.post(
        "/api/v1/tasks",
        json={
            "subject_type": "invoice",
            "subject_id": inv["id"],
            "title": "Call buyer",
            "due_at": iso(at(13, 14)),
        },
        headers=ws.headers(),
    )
    assert chase.status_code == 201, chase.text
    owner = await fetch(client, ws.headers())
    assert {"payment_due", "realisation_due"} <= {i["kind"] for i in owner}
    assert [i["ref"] for i in of_kind(owner, "task_due")] == [inv["ref"]]
    viewer = await ws.add_member(Role.VIEWER)
    seen = await fetch(client, viewer)
    assert not {"payment_due", "realisation_due"} & {i["kind"] for i in seen}
    assert {"etd", "eta"} <= {i["kind"] for i in seen}
    asked = await fetch(client, viewer, kinds=["payment_due", "realisation_due"])
    assert asked == []
    # a task on an invoice is on a record the viewer can't read: not listed either
    assert of_kind(seen, "task_due") == []


# ---------------------------------------------------------------- AC6


async def test_ac6_other_workspaces_records_never_appear(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    inv = (await pay.receivable(client, other_ws)).invoice
    await set_invoice_due(other_ws, inv["id"], date(2031, 3, 15))
    s, _ = await shipment_with_dates(client, other_ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9))
    t = await client.post(
        "/api/v1/tasks",
        json=task_body(s["id"], title="Theirs", due_at=iso(at(12, 14))),
        headers=other_ws.headers(),
    )
    assert t.status_code == 201
    assert await fetch(client, ws.headers()) == []
    theirs = await fetch(client, other_ws.headers())
    assert {"cutoff", "etd", "eta", "payment_due", "task_due"} <= {i["kind"] for i in theirs}


# ---------------------------------------------------------------- AC7


async def _populate(client: httpx.AsyncClient, ws: Workspace, n: int) -> None:
    for _ in range(n):
        s, _ = await shipment_with_dates(
            client, ws, etd=at(20), eta=at(28), si_cutoff=at(10, 9), vgm_cutoff=at(11, 9)
        )
        await client.post(
            "/api/v1/tasks",
            json=task_body(s["id"], title="Chase", due_at=iso(at(12, 14))),
            headers=ws.headers(),
        )
        inv = (await pay.receivable(client, ws)).invoice
        await set_invoice_due(ws, inv["id"], date(2031, 3, 15))
        # a task on a second record type must not add a statement
        await client.post(
            "/api/v1/tasks",
            json={
                "subject_type": "invoice",
                "subject_id": inv["id"],
                "title": "Call buyer",
                "due_at": iso(at(13, 14)),
            },
            headers=ws.headers(),
        )


async def test_ac7_at_most_nine_statements_whatever_the_size(
    client: httpx.AsyncClient, ws: Workspace, api_engine: AsyncEngine
) -> None:
    counts: list[int] = []
    for rows in (1, 3):
        await _populate(client, ws, rows)
        with counting(api_engine) as statements:
            items = await fetch(client, ws.headers())
        assert {"cutoff", "etd", "eta", "payment_due", "task_due"} <= {i["kind"] for i in items}
        counts.append(len(statements))
    assert counts[0] == counts[1], counts
    assert counts[1] <= 9, counts


# ---------------------------------------------------------------- AC8


async def test_ac8_openapi_operation(client: httpx.AsyncClient) -> None:
    spec = (await client.get("/openapi.json")).json()
    op = spec["paths"]["/api/v1/calendar"]["get"]
    assert op["operationId"] == "list_calendar_events"
    assert op["tags"] == ["calendar"]
    assert op["x-screens"] == ["CAL-01"]
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/CalendarRange")
    assert {p["name"] for p in op["parameters"]} == {"from", "to", "kind"}


async def test_calendar_needs_trade_read(client: httpx.AsyncClient) -> None:
    r = await client.get(URL, params={"from": iso(START), "to": iso(END)})
    assert r.status_code == 401


# ---------------------------------------------------------------- review round


async def test_lc_linked_later_through_the_link_flow_has_a_presentation_day(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    lc = await create_lc(client, ws, MT700_FULL.replace("LC-SYN-2026-0042", "LC-LATE-1"))
    async with tenant_session(ctx(ws), ws.sessions) as db:
        await db.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(lc["id"]))
            .values(shipment_id=None, expiry_date=date(2031, 9, 1), presentation_days=10)
        )
        db.add(
            TransportDocument(
                tenant_id=ws.tenant_id,
                shipment_id=uuid.UUID(s["id"]),
                document_type_code="BL",
                on_board_date=date(2031, 3, 5),
                draft_received_at=datetime(2031, 1, 1, tzinfo=UTC),
            )
        )
    r = await client.post(
        f"/api/v1/letters-of-credit/{lc['id']}/links",
        json={"subject_type": "shipment", "subject_id": s["id"]},
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    items = await fetch(client, ws.headers(), kinds=["lc_presentation"])
    assert [(i["id"], i["at"][:10]) for i in items] == [
        (f"lc_presentation:{lc['id']}", "2031-03-15")
    ]


async def test_archived_parents_hide_their_certificates(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    product_id = uuid.UUID(await pay.product(client, ws))
    party_id = uuid.UUID(await pay.customer(client, ws))
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add_all(
            [
                ProductCertificate(
                    tenant_id=ws.tenant_id,
                    product_id=product_id,
                    certificate_type="iso",
                    name="ISO",
                    valid_to=date(2031, 3, 25),
                ),
                PartyKycDocument(
                    tenant_id=ws.tenant_id,
                    party_id=party_id,
                    kind="trade_licence",
                    title="Licence",
                    expires_on=date(2031, 3, 27),
                ),
            ]
        )
    assert len(await fetch(client, ws.headers(), kinds=["certificate_expiry"])) == 2
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Product).where(Product.id == product_id).values(archived_at=at(1, month=1))
        )
        await s.execute(
            update(Party).where(Party.id == party_id).values(archived_at=at(1, month=1))
        )
    assert await fetch(client, ws.headers(), kinds=["certificate_expiry"]) == []


@pytest.mark.parametrize("offset_hours", [-5, 5])
async def test_all_day_dates_follow_the_callers_offset(
    client: httpx.AsyncClient, ws: Workspace, offset_hours: int
) -> None:
    tz = timezone(timedelta(hours=offset_hours))
    s = await make_shipment(client, ws)
    await lc_for(client, ws, s["id"], expiry=date(2031, 3, 1), shipped_on=None)
    other = await make_shipment(client, ws)
    await lc_for(client, ws, other["id"], expiry=date(2031, 4, 1), shipped_on=None)
    start = datetime(2031, 3, 1, tzinfo=tz)
    end = datetime(2031, 4, 1, tzinfo=tz)
    items = await fetch(client, ws.headers(), start, end, kinds=["lc_expiry"])
    assert [i["at"][:10] for i in items] == ["2031-03-01"]


async def test_live_guarantee_expiry_is_scoped_and_removed_on_release(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    from app.core import clock
    from tests.integration.money import test_bank_guarantees_api as bg

    with clock.frozen_at(bg.NOW):
        start = datetime(2027, 2, 3, tzinfo=UTC)
        end = start + timedelta(days=1)
        made = await bg.make(
            client, ws, purpose="performance", expiry_date="2027-02-03", our_ref="BG-60"
        )
        assert made["days_to_expiry"] == 60
        assert await fetch(client, ws.headers(), start, end) == []
        active = await bg.activate(client, ws, made)
        events = await fetch(client, ws.headers(), start, end)
        assert len(events) == 1
        event = events[0]
        assert event["kind"] == "guarantee_expiry"
        assert event["subject_type"] == "bank_guarantee"
        assert event["subject_id"] == active["id"]
        assert event["ref"] == "BG-60"
        assert event["all_day"]
        assert datetime.fromisoformat(event["at"]) == start
        assert await fetch(client, ws.headers(), start - timedelta(days=1), start) == []
        assert await fetch(client, other_ws.headers(), start, end) == []
        viewer = await ws.add_member(Role.VIEWER)
        assert await fetch(client, viewer, start, end) == []
        finance, member = await bg.member_headers(client, ws, Role.FINANCE)
        assert await fetch(client, finance, start, end, ["guarantee_expiry"]) == events
        dxb = await bg.dubai_entity(client, ws)
        bg.ok(
            await client.put(
                f"{bg.API}/workspace/members/{member}/entities",
                json={"entity_ids": [dxb["id"]]},
                headers=ws.headers(),
            )
        )
        assert await fetch(client, finance, start, end) == []
        assert await fetch(client, finance, start, end, ["guarantee_expiry"]) == []
        bg.ok(await bg.move(client, ws, active, "released", reason="Original returned"))
        assert await fetch(client, ws.headers(), start, end) == []


async def test_accepted_lc_maturity_is_scoped_and_removed_on_settlement(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    from tests.integration.customs import conftest as bank
    from tests.integration.masters.support import dubai_entity, member_headers

    h = ws.headers()
    lc = await bank.create_lc(client, ws, draft_terms="60 DAYS SIGHT")
    ship = await bank.make_shipment(client, ws)
    draft = await bank.create_submission(
        client,
        ws,
        await bank.bank(client, ws),
        [ship["id"]],
        route="lc",
        lc_id=lc["id"],
        tenor_days=60,
    )
    today = bank.today()
    submitted = await bank.ok(
        await bank.move(client, ws, draft, "submitted", date=today.isoformat())
    )
    maturity = today + timedelta(days=60)
    start = datetime.combine(maturity, datetime.min.time(), UTC)
    end = start + timedelta(days=1)
    kinds = ["bank_maturity"]
    assert await fetch(client, h, start, end, kinds) == []
    accepted = await bank.ok(
        await client.post(
            f"{bank.BS_URL}/{submitted['id']}/acceptance",
            json={"date": today.isoformat(), "maturity": maturity.isoformat()},
            headers={**h, **bank.match(submitted["version"])},
        )
    )
    events = await fetch(client, h, start, end, kinds)
    [event] = events
    assert event in await fetch(client, h, start, end)
    assert event["id"] == f"bank_maturity:{accepted['id']}"
    assert event["subject_type"] == "bank_submission"
    assert event["subject_id"] == accepted["id"]
    assert event["ref"] == accepted["ref"]
    assert event["all_day"]
    assert datetime.fromisoformat(event["at"]) == start
    assert await fetch(client, h, start - timedelta(days=1), start, kinds) == []
    assert await fetch(client, other_ws.headers(), start, end, kinds) == []
    for role in (Role.VIEWER, Role.OPERATIONS):
        restricted = await ws.add_member(role)
        assert await fetch(client, restricted, start, end, kinds) == []
        assert not of_kind(await fetch(client, restricted, start, end), "bank_maturity")
    finance, member = await member_headers(client, ws, Role.FINANCE)
    assert await fetch(client, finance, start, end, kinds) == events
    dxb = await dubai_entity(client, ws)
    await bank.ok(
        await client.put(
            f"{bank.API}/workspace/members/{member}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=h,
        )
    )
    assert await fetch(client, finance, start, end, kinds) == []
    await bank.ok(
        await bank.move(client, ws, accepted, "settled", date=today.isoformat(), amount="45000.50")
    )
    assert await fetch(client, h, start, end, kinds) == []
