"""The money and letter-of-credit kinds of the alerts feed (#668, ADR 0700) over HTTP: e-BRC
missing, LC shipment date, LC presentation window, LC amendment, forward cover, incentives not
credited; permissions, isolation between workspaces and legal entities, and a fixed number of
queries. Synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.bank_submission import BankSubmission
from app.models.fx_contract import FxContract
from app.models.letter_of_credit import LCAmendment, LetterOfCredit
from app.models.payments import (
    IncentiveClaim,
    RealisationCertificate,
    RealisationRecord,
)
from app.models.shipment_execution import TransportDocument
from app.repositories.entity import LegalEntityRepository
from tests.integration.alerts.test_alerts_api import (
    ALERTS,
    ENTITIES,
    NOW,
    TODAY,
    _ctx,
    _in,
    _limited_admin,
    _lut,
    codes,
    days,
    feed,
    key,
)
from tests.integration.conftest import Workspace
from tests.integration.customs.conftest import LC_URL, bank, create_lc
from tests.integration.payments.support import API, customer, invoice, ok, sales_order
from tests.integration.shipments.conftest import make_shipment
from tests.integration.test_query_counts import counting

pytestmark = pytest.mark.integration

FWD = f"{API}/fx-contracts"
MONEY_KINDS = ("ebrc_missing", "forward_cover_maturing", "incentive_not_credited")
LC_KINDS = ("lc_shipment_date_near", "lc_presentation_closing", "lc_amendment_pending")


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def at(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


async def _default_entity(ws: Workspace) -> uuid.UUID:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        return (await LegalEntityRepository(s).default()).id


# ---------------------------------------------------------------- builders


async def _realisation(
    ws: Workspace,
    invoice_id: str,
    *,
    realised_ago: int,
    deadline: date | None,
    certificate: bool = False,
    amount: str = "1000",
) -> str:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        certificate_id = None
        if certificate:
            cert = RealisationCertificate(
                tenant_id=ws.tenant_id,
                pack_code="IN",
                number=f"EBRC{uuid.uuid4().hex[:10].upper()}",
                issued_on=days(-1),
                currency="USD",
                realised_amount=Decimal(amount),
                realised_on=days(-realised_ago),
            )
            s.add(cert)
            await s.flush()
            certificate_id = cert.id
        record = RealisationRecord(
            tenant_id=ws.tenant_id,
            pack_code="IN",
            invoice_id=uuid.UUID(invoice_id),
            currency="USD",
            amount=Decimal(amount),
            realised_on=days(-realised_ago),
            current_stage="payment_received",
            deadline=deadline,
            certificate_id=certificate_id,
        )
        s.add(record)
        await s.flush()
        return str(record.id)


async def _accepted_lc(
    client: httpx.AsyncClient, ws: Workspace, *, status: str = "accepted", **values: Any
) -> dict[str, Any]:
    """An LC by hand (through the API), then its dates and status set straight in the table."""
    lc = await create_lc(client, ws)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(lc["id"]))
            .values(status=status, **values)
        )
    return lc


async def _ship(
    client: httpx.AsyncClient, ws: Workspace, lc_id: str, on_board: date | None = None
) -> str:
    """A shipment linked to the LC, with a bill of lading shipped on board when given."""
    shipment = await make_shipment(client, ws)
    ok(
        await client.post(
            f"{LC_URL}/{lc_id}/links",
            json={"subject_type": "shipment", "subject_id": shipment["id"]},
            headers=ws.headers(),
        ),
        201,
    )
    if on_board is not None:
        await _bill_of_lading(ws, shipment["id"], on_board)
    return str(shipment["id"])


async def _bill_of_lading(ws: Workspace, shipment_id: str, on_board: date) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        s.add(
            TransportDocument(
                tenant_id=ws.tenant_id,
                shipment_id=uuid.UUID(shipment_id),
                document_type_code="BL",
                on_board_date=on_board,
                draft_received_at=at(on_board),
            )
        )


async def _submission(
    client: httpx.AsyncClient, ws: Workspace, lc_id: str, status: str, bank_id: str | None = None
) -> str:
    bank_id = bank_id or await bank(client, ws)
    entity = await _default_entity(ws)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        row = BankSubmission(
            tenant_id=ws.tenant_id,
            entity_id=entity,
            ref=f"SYNBS{uuid.uuid4().hex[:8].upper()}",
            route="lc",
            lc_id=uuid.UUID(lc_id),
            bank_id=uuid.UUID(bank_id),
            currency="USD",
            amount=Decimal("1000"),
            status=status,
            status_since=NOW,
        )
        s.add(row)
        await s.flush()
        return str(row.id)


async def _amendment(ws: Workspace, lc_id: str, *, pending_for: int, number: int = 1) -> str:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        row = LCAmendment(
            tenant_id=ws.tenant_id,
            lc_id=uuid.UUID(lc_id),
            amendment_no=number,
            raw_text=":20:SYN",
            changes={},
            status="pending",
            created_at=NOW - timedelta(days=pending_for),
        )
        s.add(row)
        await s.flush()
        return str(row.id)


async def _forward(
    client: httpx.AsyncClient,
    ws: Workspace,
    *,
    maturity_in: int,
    status: str = "partly_utilised",
    balance: str = "40000",
    headers: dict[str, str] | None = None,
) -> str:
    made = ok(
        await client.post(
            FWD,
            json={
                "bank_name": "Synthetic Bank",
                "base": "USD",
                "quote": "INR",
                "amount": "100000",
                "rate": "84.25",
                "booked_on": days(-20).isoformat(),
                "maturity_date": days(maturity_in).isoformat(),
            },
            headers=headers or ws.headers(),
        ),
        201,
    )
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(FxContract)
            .where(FxContract.id == uuid.UUID(made["id"]))
            .values(
                status=status,
                balance_amount=Decimal(balance),
                utilised_amount=Decimal(100000) - Decimal(balance),
            )
        )
    return str(made["id"])


async def _claim(
    ws: Workspace,
    shipment_id: str,
    programme: str,
    status: str,
    *,
    expected: str | None = None,
    claimed: str | None = None,
    received: str | None = None,
    currency: str | None = "INR",
    entity_id: uuid.UUID | None = None,
) -> str:
    entity = entity_id or await _default_entity(ws)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        row = IncentiveClaim(
            tenant_id=ws.tenant_id,
            entity_id=entity,
            pack_code="IN",
            programme_code=programme,
            shipment_id=uuid.UUID(shipment_id),
            currency=currency,
            expected_amount=Decimal(expected) if expected else None,
            claimed_amount=Decimal(claimed) if claimed else None,
            received_amount=Decimal(received) if received else None,
            status=status,
        )
        s.add(row)
        await s.flush()
        return str(row.id)


async def _invoice(client: httpx.AsyncClient, ws: Workspace) -> str:
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    return str(
        (await invoice(client, ws, so["id"], amount="100.00", issue_date="2026-06-05"))["id"]
    )


def _by_kind(page: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [i for i in page["items"] if i["kind"] == kind]


# ---------------------------------------------------------------- AC1


async def test_ac1_ebrc_missing_after_grace_without_duplicates(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    inv = await _invoice(client, ws)
    late = await _realisation(ws, inv, realised_ago=20, deadline=days(180), amount="2500")
    no_deadline = await _realisation(ws, inv, realised_ago=16, deadline=None)
    await _realisation(ws, inv, realised_ago=5, deadline=days(180))  # inside the grace
    await _realisation(ws, inv, realised_ago=20, deadline=days(180), certificate=True)
    near = await _realisation(ws, inv, realised_ago=20, deadline=days(10))  # a proceeds alert
    passed = await _realisation(ws, inv, realised_ago=40, deadline=days(-3))

    page = await feed(client, ws.headers(), kind="ebrc_missing")
    items = page["items"]
    assert {i["subject"]["id"] for i in items} == {late, no_deadline}
    item = next(i for i in items if i["subject"]["id"] == late)
    assert item["key"] == key("ebrc_missing", "realisation", late)
    assert item["severity"] == "warning"
    assert item["due_on"] == days(-20 + 15).isoformat()
    assert item["amount"] == {"currency": "USD", "amount": "2500.0000"}
    assert item["subject"]["href"] == f"/payments/realisation?id={late}"
    assert item["subject"]["ref"] in item["title"]

    # The records already listed as proceeds alerts are not listed twice.
    everything = await feed(client, ws.headers())
    assert not {near, passed} & {i["subject"]["id"] for i in _by_kind(everything, "ebrc_missing")}


# ---------------------------------------------------------------- AC2


async def test_ac2_lc_shipment_and_presentation_windows(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    lc = await _accepted_lc(
        client, ws, latest_shipment_date=days(2), presentation_days=21, expiry_date=days(90)
    )
    lc_id = lc["id"]
    shipment_id = await _ship(client, ws, lc_id)
    owner = ws.headers()

    page = await feed(client, owner, kind=list(LC_KINDS))
    [near] = page["items"]
    assert near["kind"] == "lc_shipment_date_near"
    assert near["key"] == key("lc_shipment_date_near", "letter_of_credit", lc_id)
    assert near["severity"] == "critical"
    assert (near["due_on"], near["days_left"]) == (days(2).isoformat(), 2)
    assert near["subject"]["href"] == f"/letters-of-credit/{lc_id}"
    assert near["subject"]["ref"] == lc["lc_number"]
    assert lc["lc_number"] in near["title"]
    assert near["amount"] is None

    # Further out than 3 days: a warning; further out than 14: not listed.
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(lc_id))
            .values(latest_shipment_date=days(10))
        )
    [warn] = (await feed(client, owner, kind="lc_shipment_date_near"))["items"]
    assert warn["severity"] == "warning"
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(lc_id))
            .values(latest_shipment_date=days(30))
        )
    assert (await feed(client, owner, kind="lc_shipment_date_near"))["items"] == []

    # Shipped on board 16 days ago: no shipment alert; the 21-day window closes in 5 days.
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(lc_id))
            .values(latest_shipment_date=days(2))
        )
    await _bill_of_lading(ws, shipment_id, days(-16))
    # A later bill on a second shipment does not move the earliest date.
    await _ship(client, ws, lc_id, days(-10))
    page = await feed(client, owner, kind=list(LC_KINDS))
    [closing] = page["items"]
    assert closing["kind"] == "lc_presentation_closing"
    assert closing["key"] == key("lc_presentation_closing", "letter_of_credit", lc_id)
    assert closing["due_on"] == days(5).isoformat()
    assert (closing["severity"], closing["days_left"]) == ("warning", 5)
    assert closing["subject"]["href"] == f"/letters-of-credit/{lc_id}/presentations"
    assert closing["amount"] == {"currency": "USD", "amount": "100000.0000"}

    # A draft submission lodges nothing; a submitted one does.
    bank_id = await bank(client, ws)
    await _submission(client, ws, lc_id, "draft", bank_id)
    assert len((await feed(client, owner, kind="lc_presentation_closing"))["items"]) == 1
    await _submission(client, ws, lc_id, "submitted", bank_id)
    assert (await feed(client, owner, kind=list(LC_KINDS)))["items"] == []

    # Capped at expiry, critical inside two days.
    capped = await _accepted_lc(client, ws, latest_shipment_date=days(-17), expiry_date=days(1))
    await _ship(client, ws, capped["id"], days(-16))
    [row] = (await feed(client, owner, kind="lc_presentation_closing"))["items"]
    assert row["subject"]["id"] == capped["id"]
    assert (row["due_on"], row["severity"]) == (days(1).isoformat(), "critical")
    # A closed LC is out.
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LetterOfCredit)
            .where(LetterOfCredit.id == uuid.UUID(capped["id"]))
            .values(status="closed")
        )
    assert (await feed(client, owner, kind=list(LC_KINDS)))["items"] == []


# ---------------------------------------------------------------- AC3


async def test_ac3_pending_amendment(client: httpx.AsyncClient, ws: Workspace) -> None:
    lc = await _accepted_lc(client, ws, latest_shipment_date=days(60))
    amendment = await _amendment(ws, lc["id"], pending_for=9)
    young = await _accepted_lc(client, ws, latest_shipment_date=days(60))
    young_amendment = await _amendment(ws, young["id"], pending_for=4)

    page = await feed(client, ws.headers(), kind="lc_amendment_pending")
    by_id = {i["subject"]["id"]: i for i in page["items"]}
    assert set(by_id) == {amendment, young_amendment}
    old = by_id[amendment]
    assert old["key"] == key("lc_amendment_pending", "lc_amendment", amendment)
    assert old["severity"] == "critical"
    assert old["due_on"] == days(-6).isoformat()
    assert old["subject"]["href"] == f"/letters-of-credit/{lc['id']}/amendments"
    assert old["subject"]["ref"] == f"{lc['lc_number']} #1"
    assert by_id[young_amendment]["severity"] == "warning"

    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(LCAmendment)
            .where(LCAmendment.id == uuid.UUID(amendment))
            .values(status="accepted", decided_by=ws.owner_id, decided_at=NOW)
        )
    page = await feed(client, ws.headers(), kind="lc_amendment_pending")
    assert [i["subject"]["id"] for i in page["items"]] == [young_amendment]


# ---------------------------------------------------------------- AC4


async def test_ac4_forward_cover_balance_near_maturity(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    near = await _forward(client, ws, maturity_in=10)
    await _forward(client, ws, maturity_in=10, status="utilised", balance="0")
    await _forward(client, ws, maturity_in=40)
    await _forward(client, ws, maturity_in=10, status="rolled_over")
    soon = await _forward(client, ws, maturity_in=2, status="booked", balance="100000")

    page = await feed(client, ws.headers(), kind="forward_cover_maturing")
    by_id = {i["subject"]["id"]: i for i in page["items"]}
    assert set(by_id) == {near, soon}
    item = by_id[near]
    assert item["key"] == key("forward_cover_maturing", "fx_contract", near)
    assert (item["severity"], item["days_left"]) == ("warning", 10)
    assert item["amount"] == {"currency": "USD", "amount": "40000.0000"}
    assert item["subject"]["href"] == f"/payments/forwards?id={near}"
    assert by_id[soon]["severity"] == "critical"

    # A member limited to an entity sees none: forward contracts belong to no entity.
    entities = ok(await client.get(ENTITIES, headers=ws.headers()))["items"]
    a = next(e for e in entities if e["is_default"])["id"]
    limited = await _limited_admin(client, ws, a)
    assert (await feed(client, limited, kind="forward_cover_maturing"))["items"] == []


# ---------------------------------------------------------------- AC5


async def test_ac5_incentives_not_credited_with_shortfall(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    shipment = await make_shipment(client, ws)
    sid = shipment["id"]
    claimed = await _claim(ws, sid, "RODTEP", "claimed", expected="1000")
    sanctioned = await _claim(ws, sid, "DRAWBACK", "sanctioned", expected="900", claimed="800")
    short = await _claim(ws, sid, "ADVANCE_AUTH", "received", claimed="500", received="450")
    await _claim(ws, sid, "EPCG", "received", claimed="500", received="500")
    await _claim(ws, sid, "NOCURRENCY", "claimed", currency=None)
    await _claim(ws, sid, "ELIGIBLE", "eligible", expected="10")

    page = await feed(client, ws.headers(), kind="incentive_not_credited")
    by_id = {i["subject"]["id"]: i for i in page["items"]}
    assert set(by_id) == {claimed, sanctioned, short}
    assert {k: (v["amount"]["amount"], v["severity"]) for k, v in by_id.items()} == {
        claimed: ("1000.0000", "info"),
        sanctioned: ("800.0000", "warning"),
        short: ("50.0000", "warning"),
    }
    item = by_id[sanctioned]
    assert item["key"] == key("incentive_not_credited", "incentive_claim", sanctioned)
    assert item["amount"]["currency"] == "INR"
    assert item["subject"]["href"] == f"/payments/incentives?id={sanctioned}"
    assert shipment["ref"] in item["subject"]["ref"]
    assert item["due_on"] is None


# ---------------------------------------------------------------- AC6


async def test_ac6_permissions_tenant_and_entity_scope(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    entities = ok(await client.get(ENTITIES, headers=ws.headers()))["items"]
    a = next(e for e in entities if e["is_default"])["id"]
    b = ok(
        await client.post(
            ENTITIES,
            json={
                "code": "GUJ",
                "legal_name": f"Synthetic Gujarat Exports {uuid.uuid4().hex[:6]}",
                "country": "IN",
                "base_currency": "INR",
                "timezone": "Asia/Kolkata",
            },
            headers=ws.headers(),
        ),
        201,
    )["id"]
    in_a, in_b = _in(ws, a), _in(ws, b)
    keys: dict[str, dict[str, str]] = {}
    for name, scoped, entity in (("a", in_a, a), ("b", in_b, b)):
        lc = await _accepted_lc(client, scoped, latest_shipment_date=days(2))
        shipment = await make_shipment(client, scoped)
        claim = await _claim(
            ws, shipment["id"], "RODTEP", "claimed", expected="100", entity_id=uuid.UUID(entity)
        )
        keys[name] = {
            "lc": key("lc_shipment_date_near", "letter_of_credit", lc["id"]),
            "claim": key("incentive_not_credited", "incentive_claim", claim),
        }
    owner = ws.headers()
    everything = {i["key"] for i in (await feed(client, owner))["items"]}
    assert {*keys["a"].values(), *keys["b"].values()} <= everything

    # Operations has trade but no finance access: the LC kinds, none of the money ones.
    ops = await ws.add_member(Role.OPERATIONS)
    seen = await feed(client, ops)
    kinds = {i["kind"] for i in seen["items"]}
    assert "lc_shipment_date_near" in kinds
    assert not kinds & set(MONEY_KINDS)
    denied = await client.post(
        f"{ALERTS}/{keys['a']['claim']}/snooze", json={"days": 1}, headers=ops
    )
    assert denied.status_code == 403

    # A member limited to entity A: A's items, none of B's.
    member_a = await _limited_admin(client, ws, a)
    mine = {i["key"] for i in (await feed(client, member_a))["items"]}
    assert set(keys["a"].values()) <= mine
    assert not mine & set(keys["b"].values())
    for other in keys["b"].values():
        r = await client.post(f"{ALERTS}/{other}/snooze", json={"days": 1}, headers=member_a)
        assert codes(r, 404) == "alert_not_found"

    # Another workspace: nothing, and every key of this one is 404.
    theirs = other_ws.headers()
    assert (await feed(client, theirs))["items"] == []
    for mine_key in (*keys["a"].values(), *keys["b"].values()):
        r = await client.post(f"{ALERTS}/{mine_key}/snooze", json={"days": 1}, headers=theirs)
        assert codes(r, 404) == "alert_not_found"


# ---------------------------------------------------------------- AC7


async def _one_of_each(client: httpx.AsyncClient, ws: Workspace, n: int) -> None:
    inv = await _invoice(client, ws)
    await _realisation(ws, inv, realised_ago=20, deadline=days(180))
    await _forward(client, ws, maturity_in=5 + n)
    shipment = await make_shipment(client, ws)
    await _claim(ws, shipment["id"], f"PRG{n}", "claimed", expected="10")
    lc = await _accepted_lc(client, ws, latest_shipment_date=days(3 + n))
    await _amendment(ws, lc["id"], pending_for=5)
    shipped = await _accepted_lc(client, ws, latest_shipment_date=days(-17), expiry_date=days(4))
    await _ship(client, ws, shipped["id"], days(-16))


async def test_ac7_fixed_queries(
    client: httpx.AsyncClient, ws: Workspace, api_engine: AsyncEngine
) -> None:
    await _one_of_each(client, ws, 0)
    with counting(api_engine) as few:
        page = ok(await client.get(ALERTS, headers=ws.headers()))
    kinds = {i["kind"] for i in page["items"]}
    assert set(MONEY_KINDS) | set(LC_KINDS) <= kinds
    for n in range(1, 5):
        await _one_of_each(client, ws, n)
    with counting(api_engine) as many:
        page = ok(await client.get(ALERTS, headers=ws.headers()))
    assert len(_by_kind(page, "incentive_not_credited")) == 5
    assert len(_by_kind(page, "lc_presentation_closing")) == 5
    assert len(many) == len(few), (len(few), len(many))


# ---------------------------------------------------------------- boundaries (review)


def _by_subject(page: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["subject"]["id"]: i for i in page["items"]}


async def test_money_boundaries_in_and_out_by_one_day(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    inv = await _invoice(client, ws)
    in_15 = await _realisation(ws, inv, realised_ago=15, deadline=days(180))
    out_14 = await _realisation(ws, inv, realised_ago=14, deadline=days(180))
    out_d30 = await _realisation(ws, inv, realised_ago=20, deadline=days(30))
    in_d31 = await _realisation(ws, inv, realised_ago=20, deadline=days(31))
    seen = _by_subject(await feed(client, ws.headers(), kind="ebrc_missing"))
    assert set(seen) == {in_15, in_d31}
    assert out_14 not in seen
    assert out_d30 not in seen
    assert seen[in_15]["due_on"] == TODAY.isoformat()

    f15 = await _forward(client, ws, maturity_in=15)
    f16 = await _forward(client, ws, maturity_in=16)
    f3 = await _forward(client, ws, maturity_in=3)
    f4 = await _forward(client, ws, maturity_in=4)
    seen = _by_subject(await feed(client, ws.headers(), kind="forward_cover_maturing"))
    assert set(seen) == {f15, f3, f4}
    assert f16 not in seen
    assert [seen[f]["severity"] for f in (f3, f4, f15)] == ["critical", "warning", "warning"]


async def test_lc_boundaries_in_and_out_by_one_day(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    ship: dict[int, str] = {}
    for n in (3, 4, 14, 15):
        ship[n] = (await _accepted_lc(client, ws, latest_shipment_date=days(n)))["id"]
    seen = _by_subject(await feed(client, ws.headers(), kind="lc_shipment_date_near"))
    assert set(seen) == {ship[3], ship[4], ship[14]}
    assert [seen[ship[n]]["severity"] for n in (3, 4, 14)] == ["critical", "warning", "warning"]

    # Presentation deadline = on board + 21 days (expiry is far off).
    present: dict[int, str] = {}
    for left in (2, 3, 7, 8):
        lc = await _accepted_lc(client, ws, latest_shipment_date=days(-30))
        await _ship(client, ws, lc["id"], days(left - 21))
        present[left] = lc["id"]
    seen = _by_subject(await feed(client, ws.headers(), kind="lc_presentation_closing"))
    assert set(seen) == {present[2], present[3], present[7]}
    assert [seen[present[n]]["severity"] for n in (2, 3, 7)] == ["critical", "warning", "warning"]
    assert seen[present[7]]["due_on"] == days(7).isoformat()

    lc = await _accepted_lc(client, ws, latest_shipment_date=days(60))
    seven = await _amendment(ws, lc["id"], pending_for=7)
    eight = await _amendment(ws, lc["id"], pending_for=8, number=2)
    seen = _by_subject(await feed(client, ws.headers(), kind="lc_amendment_pending"))
    assert (seen[seven]["severity"], seen[eight]["severity"]) == ("warning", "critical")


async def test_the_tenants_calendar_decides_the_day(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await client.patch(
        f"{API}/workspace", json={"timezone": "Asia/Kolkata"}, headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    lc = await _accepted_lc(client, ws, latest_shipment_date=days(60))
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        row = LCAmendment(
            tenant_id=ws.tenant_id,
            lc_id=uuid.UUID(lc["id"]),
            amendment_no=1,
            raw_text=":20:SYN",
            changes={},
            status="pending",
            created_at=at(days(-5), 20),  # 01:30 the next day in Kolkata
        )
        s.add(row)
        await s.flush()
        amendment = str(row.id)
    [item] = (await feed(client, ws.headers(), kind="lc_amendment_pending"))["items"]
    assert item["subject"]["id"] == amendment
    assert item["due_on"] == days(-1).isoformat()  # arrived on day -4 in Kolkata, not -5

    # Late evening in UTC is already the next day in Kolkata: 16 days out is 15 there.
    f16 = await _forward(client, ws, maturity_in=16)
    assert f16 not in {i["subject"]["id"] for i in (await feed(client, ws.headers()))["items"]}
    with clock.frozen_at(at(TODAY, 20)):
        [item] = (await feed(client, ws.headers(), kind="forward_cover_maturing"))["items"]
    assert (item["subject"]["id"], item["days_left"]) == (f16, 15)


async def test_restricted_member_misses_other_entities_money_and_lc_items(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    entities = ok(await client.get(ENTITIES, headers=ws.headers()))["items"]
    a = next(e for e in entities if e["is_default"])["id"]
    b = ok(
        await client.post(
            ENTITIES,
            json={
                "code": "GUJ",
                "legal_name": f"Synthetic Gujarat Exports {uuid.uuid4().hex[:6]}",
                "country": "IN",
                "base_currency": "INR",
                "timezone": "Asia/Kolkata",
            },
            headers=ws.headers(),
        ),
        201,
    )["id"]
    await _lut(ws, b)
    in_b = _in(ws, b)
    inv = await _invoice(client, in_b)
    record = await _realisation(ws, inv, realised_ago=20, deadline=days(180))
    lc = await _accepted_lc(client, in_b, latest_shipment_date=days(-30))
    await _ship(client, in_b, lc["id"], days(-16))
    amendment = await _amendment(ws, lc["id"], pending_for=9)
    wanted = {
        key("ebrc_missing", "realisation", record),
        key("lc_presentation_closing", "letter_of_credit", lc["id"]),
        key("lc_amendment_pending", "lc_amendment", amendment),
    }
    kinds = ["ebrc_missing", "lc_presentation_closing", "lc_amendment_pending"]
    owner = {i["key"] for i in (await feed(client, ws.headers(), kind=kinds))["items"]}
    assert wanted <= owner
    member_a = await _limited_admin(client, ws, a)
    assert not wanted & {i["key"] for i in (await feed(client, member_a, kind=kinds))["items"]}
    member_b = await _limited_admin(client, ws, b)
    assert wanted <= {i["key"] for i in (await feed(client, member_b, kind=kinds))["items"]}
