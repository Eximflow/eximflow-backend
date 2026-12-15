"""The alerts feed over HTTP (#651, ADR 0700, HOM-04 / HOM-01): the four kinds from existing
records, filters, counts and the cursor, snooze, assign with its notification, permissions per
source, and isolation between workspaces and legal entities. Synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.company import CompanyRegistration
from app.repositories.entity import LegalEntityRepository
from tests.integration.buying.support import Masters, masters, opening_lot, warehouse
from tests.integration.buying.support import sales_order as stock_order
from tests.integration.conftest import Workspace
from tests.integration.payments.money_support import allocate
from tests.integration.payments.support import customer, invoice, ok, payment, sales_order
from tests.integration.platform_access.support import create_role, member_with_role
from tests.integration.test_query_counts import counting

pytestmark = pytest.mark.integration

API = "/api/v1"
ALERTS = f"{API}/alerts"
ENTITIES = f"{API}/entities"
# Export invoices are realised within nine months of the invoice for those issued from
# 2026-06-05 (ADR 0105): one of 2026-06-05 falls due on 2027-03-05, ten days after this "today".
NOW = datetime(2027, 2, 23, 10, 0, tzinfo=UTC)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def days(n: int) -> date:
    return TODAY + timedelta(days=n)


def key(kind: str, subject_type: str, subject_id: str | uuid.UUID) -> str:
    return f"{kind}:{subject_type}:{subject_id}"


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def _rows(ws: Workspace, sql: str, **params: Any) -> Sequence[Any]:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        return (await s.execute(text(sql), params)).all()


async def feed(
    client: httpx.AsyncClient, headers: dict[str, str], code: int = 200, **params: Any
) -> dict[str, Any]:
    return ok(await client.get(ALERTS, params=params, headers=headers), code)


def codes(r: httpx.Response, status: int) -> str | None:
    assert r.status_code == status, r.text
    body: dict[str, Any] = r.json()
    return (body.get("details") or {}).get("code")


async def _uid(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    return str(ok(await client.get(f"{API}/me", headers=headers))["user_id"])


async def _registration(
    ws: Workspace,
    valid_to: date,
    number: str = "0123456789",
    type_code: str = "IEC",
    entity_id: str | None = None,
) -> str:
    """A registration of the default entity, straight into the table (no reminder timers)."""
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        entity_uuid = (
            uuid.UUID(entity_id) if entity_id else (await LegalEntityRepository(s).default()).id
        )
        reg = CompanyRegistration(
            tenant_id=ws.tenant_id,
            entity_id=entity_uuid,
            country="IN",
            type_code=type_code,
            number=number,
            valid_to=valid_to,
            print_on_documents=False,
        )
        s.add(reg)
        await s.flush()
        return str(reg.id)


async def _free_lot(
    client: httpx.AsyncClient, ws: Workspace, m: Masters, expires: date, qty: str = "100"
) -> dict[str, Any]:
    return await opening_lot(client, ws, m.sorbitol, qty, expires=expires)


async def _full_lot(
    client: httpx.AsyncClient, ws: Workspace, m: Masters, expires: date
) -> dict[str, Any]:
    """A lot with all its stock allocated to a sales-order line."""
    so = await stock_order(client, ws, m, m.sorbitol, "500")
    lot = await opening_lot(client, ws, m.sorbitol, "100", expires=expires)
    r = await client.post(
        f"{API}/lots/{lot['id']}/allocations",
        json={"sales_order_line_id": so["lines"][0]["id"], "quantity": "100"},
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    return lot


@dataclass(frozen=True)
class World:
    passed: str  # invoice whose proceeds deadline has passed
    near: str  # invoice whose deadline is in 10 days
    lot: str  # free stock, expires in 5 days
    full_lot: str  # all stock allocated, expires in 5 days
    registration: str  # expires in 20 days
    masters: Masters

    @property
    def keys(self) -> dict[str, str]:
        return {
            "passed": key("proceeds_deadline_passed", "invoice", self.passed),
            "near": key("proceeds_deadline_near", "invoice", self.near),
            "lot": key("lot_expiring_unallocated", "lot", self.lot),
            "registration": key("registration_expiring", "company_registration", self.registration),
        }


async def _world(client: httpx.AsyncClient, ws: Workspace) -> World:
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    passed = await invoice(client, ws, so["id"], amount="100.00", issue_date="2025-01-15")
    near = await invoice(client, ws, so["id"], amount="200.00", issue_date="2026-06-05")
    m = await masters(client, ws)
    lot = await _free_lot(client, ws, m, days(5))
    full = await _full_lot(client, ws, m, days(5))
    reg = await _registration(ws, days(20))
    return World(passed["id"], near["id"], lot["id"], full["id"], reg, m)


# ---------------------------------------------------------------- AC1


async def test_ac1_the_four_kinds_from_existing_records(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    page = await feed(client, ws.headers())

    items = page["items"]
    assert [(i["kind"], i["severity"]) for i in items] == [
        ("proceeds_deadline_passed", "critical"),
        ("lot_expiring_unallocated", "warning"),
        ("proceeds_deadline_near", "warning"),
        ("registration_expiring", "warning"),
    ]
    # The fully allocated lot is not in the feed.
    assert all(w.full_lot not in i["key"] for i in items)
    assert page["next_cursor"] is None
    assert page["counts"] == {
        "total": 4,
        "critical": 1,
        "warning": 3,
        "info": 0,
        "assigned_to_me": 0,
        "snoozed": 0,
    }

    passed, lot, near, reg = items
    assert passed["key"] == w.keys["passed"]
    assert passed["kind_label"] == "Proceeds deadline passed"
    assert passed["severity_label"] == "Act now"
    assert passed["due_on"] == "2025-10-15"
    assert passed["days_left"] == (date(2025, 10, 15) - TODAY).days
    assert passed["subject"]["type"] == "invoice"
    assert passed["subject"]["id"] == w.passed
    assert passed["subject"]["href"] == f"/payments/invoices/{w.passed}"
    assert passed["subject"]["ref"]
    assert passed["subject"]["ref"] in passed["title"]
    assert "15 Oct 2025" in passed["title"]
    assert passed["amount"] == {"currency": "USD", "amount": "100.0000"}
    assert passed["assignee_user_id"] is None
    assert passed["snoozed_until"] is None
    assert [a["code"] for a in passed["actions"]] == ["open", "snooze", "assign"]
    assert passed["actions"][0]["href"] == passed["subject"]["href"]

    assert near["key"] == w.keys["near"]
    assert (near["due_on"], near["days_left"]) == (days(10).isoformat(), 10)
    assert near["amount"] == {"currency": "USD", "amount": "200.0000"}

    assert lot["key"] == w.keys["lot"]
    assert (lot["due_on"], lot["days_left"]) == (days(5).isoformat(), 5)
    assert lot["subject"]["href"] == f"/stock/lots/{w.lot}"
    assert lot["amount"] is None
    assert "Sorbitol" in lot["title"]
    assert lot["message"] == "100 KGM not allocated"

    assert reg["key"] == w.keys["registration"]
    assert (reg["due_on"], reg["days_left"]) == (days(20).isoformat(), 20)
    assert reg["subject"]["href"] == f"/settings/registrations?id={reg['subject']['id']}"
    assert reg["subject"]["ref"] == "0123456789"
    assert reg["amount"] is None


async def test_the_edges_of_the_four_kinds(client: httpx.AsyncClient, ws: Workspace) -> None:
    m = await masters(client, ws)
    today_lot = await _free_lot(client, ws, m, TODAY)
    past_lot = await _free_lot(client, ws, m, days(-3))
    far_lot = await _free_lot(client, ws, m, days(200))
    no_expiry = await opening_lot(client, ws, m.sorbitol, "10")
    expired_reg = await _registration(ws, days(-2), "EXPIRED001")
    soon_reg = await _registration(ws, days(45), "SOON000001")
    far_reg = await _registration(ws, days(90), "FAR0000001")

    by_key = {i["key"]: i for i in (await feed(client, ws.headers()))["items"]}

    def lot_key(lot: dict[str, Any]) -> str:
        return key("lot_expiring_unallocated", "lot", lot["id"])

    def reg_key(registration_id: str) -> str:
        return key("registration_expiring", "company_registration", registration_id)

    # Expiring today: warning, 0 days; already expired: critical, negative days.
    assert (by_key[lot_key(today_lot)]["severity"], by_key[lot_key(today_lot)]["days_left"]) == (
        "warning",
        0,
    )
    assert (by_key[lot_key(past_lot)]["severity"], by_key[lot_key(past_lot)]["days_left"]) == (
        "critical",
        -3,
    )
    assert "expired" in by_key[lot_key(past_lot)]["title"]
    # Far away or without a date: nothing.
    assert lot_key(far_lot) not in by_key
    assert lot_key(no_expiry) not in by_key
    assert (
        by_key[reg_key(expired_reg)]["severity"],
        by_key[reg_key(expired_reg)]["days_left"],
    ) == (
        "critical",
        -2,
    )
    assert by_key[reg_key(soon_reg)]["severity"] == "info"
    assert reg_key(far_reg) not in by_key
    # A paid invoice whose realisation record is still open past its deadline: a "realisation"
    # subject linking to the exact realisation.
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    paid = await invoice(client, ws, so["id"], amount="50.00", issue_date="2025-02-01")
    p = await payment(client, ws, "50.00", value_date="2025-03-01", payer_party_id=cust)
    await allocate(client, ws, p["id"], paid["id"], "50.00")
    items = (await feed(client, ws.headers()))["items"]
    [record] = [i for i in items if i["subject"]["type"] == "realisation"]
    assert record["kind"] == "proceeds_deadline_passed"
    assert record["key"].startswith("proceeds_deadline_passed:realisation:")
    assert record["subject"]["href"] == f"/payments/realisation?id={record['subject']['id']}"
    assert record["due_on"] == "2025-11-01"
    assert record["amount"] == {"currency": "USD", "amount": "50.0000"}


# ---------------------------------------------------------------- AC2


async def test_ac2_filters_counts_and_cursor(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    arjun = await ws.add_member(Role.SALES, name="Arjun Synthetic")
    arjun_id = await _uid(client, arjun)
    ok(
        await client.put(
            f"{ALERTS}/{w.keys['lot']}/assignee",
            json={"assignee_user_id": arjun_id},
            headers=ws.headers(),
        )
    )
    owner = ws.headers()
    every = await feed(client, owner)
    assert [i["key"] for i in every["items"]] == [
        w.keys["passed"],
        w.keys["lot"],
        w.keys["near"],
        w.keys["registration"],
    ]

    only_lots = await feed(client, owner, kind="lot_expiring_unallocated")
    assert [i["key"] for i in only_lots["items"]] == [w.keys["lot"]]
    assert only_lots["counts"] == {
        "total": 1,
        "critical": 0,
        "warning": 1,
        "info": 0,
        "assigned_to_me": 0,
        "snoozed": 0,
    }
    proceeds = await feed(
        client, owner, kind=["proceeds_deadline_passed", "proceeds_deadline_near"]
    )
    assert [i["key"] for i in proceeds["items"]] == [w.keys["passed"], w.keys["near"]]
    assert (proceeds["counts"]["total"], proceeds["counts"]["critical"]) == (2, 1)

    critical = await feed(client, owner, severity="critical")
    assert [i["key"] for i in critical["items"]] == [w.keys["passed"]]
    both = await feed(client, owner, severity=["critical", "info"])
    assert [i["key"] for i in both["items"]] == [w.keys["passed"]]

    # `due_before` is inclusive; an alert without a date never matches it.
    due = await feed(client, owner, due_before=days(10).isoformat())
    assert [i["key"] for i in due["items"]] == [w.keys["passed"], w.keys["lot"], w.keys["near"]]
    assert due["counts"]["total"] == 3

    assert [i["key"] for i in (await feed(client, owner, assignee="none"))["items"]] == [
        w.keys["passed"],
        w.keys["near"],
        w.keys["registration"],
    ]
    assert (await feed(client, owner, assignee="me"))["items"] == []
    mine = await feed(client, arjun, assignee="me")
    assert [i["key"] for i in mine["items"]] == [w.keys["lot"]]
    assert mine["items"][0]["assignee_name"] == "Arjun Synthetic"
    assert mine["counts"]["assigned_to_me"] == 1
    by_id = await feed(client, owner, assignee=arjun_id)
    assert [i["key"] for i in by_id["items"]] == [w.keys["lot"]]

    # The cursor yields the rest with no overlap.
    first = await feed(client, owner, limit=2)
    assert [i["key"] for i in first["items"]] == [w.keys["passed"], w.keys["lot"]]
    assert first["next_cursor"]
    assert first["counts"]["total"] == 4  # counts ignore the page
    second = await feed(client, owner, limit=2, cursor=first["next_cursor"])
    assert [i["key"] for i in second["items"]] == [w.keys["near"], w.keys["registration"]]
    assert second["next_cursor"] is None
    assert {i["key"] for i in first["items"]}.isdisjoint(i["key"] for i in second["items"])

    # `GET /alerts/count` is the unfiltered counts.
    counted = ok(await client.get(f"{ALERTS}/count", headers=owner))
    assert counted == every["counts"]
    assert ok(await client.get(f"{ALERTS}/count", headers=arjun))["assigned_to_me"] == 1

    # Bad input.
    assert (
        await client.get(ALERTS, params={"cursor": "nonsense"}, headers=owner)
    ).status_code == 400
    assert (
        await client.get(ALERTS, params={"assignee": "bogus"}, headers=owner)
    ).status_code == 422
    assert (
        await client.get(ALERTS, params={"severity": "bogus"}, headers=owner)
    ).status_code == 422
    assert (await client.get(ALERTS, params={"kind": "bogus"}, headers=owner)).status_code == 422


async def test_the_feed_reads_a_fixed_number_of_queries(
    client: httpx.AsyncClient, ws: Workspace, api_engine: AsyncEngine
) -> None:
    m = await masters(client, ws)
    await _free_lot(client, ws, m, days(5))
    await _registration(ws, days(20), "FEW0000001")
    with counting(api_engine) as few:
        ok(await client.get(ALERTS, headers=ws.headers()))
    for n in range(4):
        await _free_lot(client, ws, m, days(6 + n))
        await _registration(ws, days(21 + n), f"MANY00000{n}")
    with counting(api_engine) as many:
        page = ok(await client.get(ALERTS, headers=ws.headers()))
    assert page["counts"]["total"] == 10
    assert len(many) == len(few), (len(few), len(many))


# ---------------------------------------------------------------- AC3


async def test_ac3_snooze_hides_until_it_passes(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    owner = ws.headers()
    url = f"{ALERTS}/{w.keys['lot']}/snooze"

    snoozed = ok(await client.post(url, json={"days": 3}, headers=owner))
    assert snoozed["key"] == w.keys["lot"]
    assert datetime.fromisoformat(snoozed["snoozed_until"]) == NOW + timedelta(days=3)

    page = await feed(client, owner)
    assert w.keys["lot"] not in [i["key"] for i in page["items"]]
    assert (page["counts"]["total"], page["counts"]["snoozed"]) == (3, 1)
    shown = await feed(client, owner, include_snoozed="true")
    assert w.keys["lot"] in [i["key"] for i in shown["items"]]
    assert shown["counts"]["total"] == 3
    assert ok(await client.get(f"{ALERTS}/count", headers=owner))["snoozed"] == 1

    # Once the clock passes `snoozed_until` it is back.
    with clock.frozen_at(NOW + timedelta(days=3, hours=1)):
        back = await feed(client, owner)
        assert w.keys["lot"] in [i["key"] for i in back["items"]]
        assert (back["counts"]["total"], back["counts"]["snoozed"]) == (4, 0)

    # Snoozing again replaces the date; DELETE brings it back at once.
    again = ok(await client.post(url, json={"days": 10}, headers=owner))
    assert datetime.fromisoformat(again["snoozed_until"]) == NOW + timedelta(days=10)
    cleared = ok(await client.delete(url, headers=owner))
    assert cleared["snoozed_until"] is None
    assert (await feed(client, owner))["counts"]["total"] == 4
    # Nothing to undo: still 200, nothing written.
    assert ok(await client.delete(url, headers=owner))["snoozed_until"] is None

    audit = await _rows(
        ws,
        "SELECT summary, changes FROM audit_log WHERE subject_type = 'alert_state'"
        " ORDER BY created_at",
    )
    assert len(audit) == 3  # snoozed, snoozed again, brought back
    assert set(audit[0][1]) == {"snoozed_until"}
    assert audit[0][1]["snoozed_until"]["from"] is None
    assert audit[2][1]["snoozed_until"]["to"] is None
    events = await _rows(
        ws,
        "SELECT type, subject_type, payload FROM domain_events WHERE type LIKE 'alert.%'"
        " AND subject_id = :id ORDER BY created_at",
        id=uuid.UUID(w.lot),
    )
    assert [e[0] for e in events] == ["alert.snoozed", "alert.snoozed", "alert.unsnoozed"]
    assert {e[1] for e in events} == {"lot"}
    assert events[0][2]["key"] == w.keys["lot"]
    assert events[0][2]["permission"] == "trade:read"
    states = await _rows(ws, "SELECT count(*) FROM alert_states")
    assert states[0][0] == 1  # one row per key


async def test_unsnoozing_a_lapsed_snooze_is_a_no_op(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    url = f"{ALERTS}/{w.keys['lot']}/snooze"
    ok(await client.post(url, json={"days": 1}, headers=ws.headers()))
    sql = "SELECT count(*) FROM audit_log WHERE subject_type = 'alert_state'"
    ev = "SELECT count(*) FROM domain_events WHERE type = 'alert.unsnoozed'"
    with clock.frozen_at(NOW + timedelta(days=2)):
        assert ok(await client.delete(url, headers=ws.headers()))["key"] == w.keys["lot"]
    assert (await _rows(ws, sql))[0][0] == 1  # only the snooze
    assert (await _rows(ws, ev))[0][0] == 0


async def test_snooze_range_and_bad_input(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    owner = ws.headers()
    url = f"{ALERTS}/{w.keys['lot']}/snooze"

    soon = await client.post(
        url, json={"until": (NOW + timedelta(minutes=30)).isoformat()}, headers=owner
    )
    assert codes(soon, 422) == "snooze_range"
    far = await client.post(
        url, json={"until": (NOW + timedelta(days=91)).isoformat()}, headers=owner
    )
    assert codes(far, 422) == "snooze_range"
    assert (await client.post(url, json={"days": 120}, headers=owner)).status_code == 422
    assert (await client.post(url, json={}, headers=owner)).status_code == 422
    both = {"days": 2, "until": (NOW + timedelta(days=2)).isoformat()}
    assert (await client.post(url, json=both, headers=owner)).status_code == 422
    # The edges that are allowed: 90 days.
    edge = ok(await client.post(url, json={"days": 90}, headers=owner))
    assert datetime.fromisoformat(edge["snoozed_until"]) == NOW + timedelta(days=90)
    # Nothing was written by the refused calls.
    assert (await _rows(ws, "SELECT count(*) FROM audit_log WHERE subject_type = 'alert_state'"))[
        0
    ][0] == 1

    # A key no source produces: malformed (422), unknown kind or record (404).
    assert (
        await client.post(f"{ALERTS}/not-a-key/snooze", json={"days": 1}, headers=owner)
    ).status_code == 422
    nothing = key("ebrc_missing", "invoice", uuid.uuid4())
    assert (
        codes(await client.post(f"{ALERTS}/{nothing}/snooze", json={"days": 1}, headers=owner), 404)
        == "alert_not_found"
    )
    gone = key("lot_expiring_unallocated", "lot", uuid.uuid4())
    assert (
        codes(await client.post(f"{ALERTS}/{gone}/snooze", json={"days": 1}, headers=owner), 404)
        == "alert_not_found"
    )
    # An alert that stopped being produced is not found either (the lot is fully allocated now).
    full = key("lot_expiring_unallocated", "lot", w.full_lot)
    assert (
        codes(await client.post(f"{ALERTS}/{full}/snooze", json={"days": 1}, headers=owner), 404)
        == "alert_not_found"
    )


# ---------------------------------------------------------------- AC4


async def test_ac4_assign_notifies_the_assignee(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    owner = ws.headers()
    arjun = await ws.add_member(Role.SALES, name="Arjun Synthetic")
    arjun_id = await _uid(client, arjun)
    owner_id = str(ws.owner_id)
    url = f"{ALERTS}/{w.keys['lot']}/assignee"

    item = ok(await client.put(url, json={"assignee_user_id": arjun_id}, headers=owner))
    assert (item["assignee_user_id"], item["assignee_name"]) == (arjun_id, "Arjun Synthetic")
    assert ok(await client.get(f"{ALERTS}/count", headers=arjun))["assigned_to_me"] == 1
    assert ok(await client.get(f"{ALERTS}/count", headers=owner))["assigned_to_me"] == 0
    listed = (await feed(client, arjun, assignee="me"))["items"]
    assert [i["key"] for i in listed] == [w.keys["lot"]]

    notes = await _rows(
        ws,
        "SELECT recipient_id, title, body, in_app, emailed, subject_type FROM notifications"
        " WHERE kind = 'alert_assigned'",
    )
    assert len(notes) == 1
    assert str(notes[0][0]) == arjun_id
    assert notes[0][1] == "Synthetic Owner assigned you an alert"
    assert notes[0][2] == item["title"]
    assert (notes[0][3], notes[0][4], notes[0][5]) == (True, False, "lot")
    seen = ok(await client.get(f"{API}/notifications", headers=arjun))
    assert [n["kind"] for n in seen["items"]] == ["alert_assigned"]

    # The same assignee again: nothing changes, nobody is told twice.
    ok(await client.put(url, json={"assignee_user_id": arjun_id}, headers=owner))
    # Assigning to yourself tells no one (the actor is never notified).
    reg_url = f"{ALERTS}/{w.keys['registration']}/assignee"
    mine = ok(await client.put(reg_url, json={"assignee_user_id": owner_id}, headers=owner))
    assert mine["assignee_user_id"] == owner_id
    # A member who can't read the source's records is assigned but not told.
    viewer = await ws.add_member(Role.VIEWER)
    viewer_id = await _uid(client, viewer)
    ok(
        await client.put(
            f"{ALERTS}/{w.keys['passed']}/assignee",
            json={"assignee_user_id": viewer_id},
            headers=owner,
        )
    )
    assert len(await _rows(ws, "SELECT 1 FROM notifications WHERE kind = 'alert_assigned'")) == 1

    # `null` clears it.
    cleared = ok(await client.put(url, json={"assignee_user_id": None}, headers=owner))
    assert (cleared["assignee_user_id"], cleared["assignee_name"]) == (None, None)
    assert ok(await client.get(f"{ALERTS}/count", headers=arjun))["assigned_to_me"] == 0
    assert len(await _rows(ws, "SELECT 1 FROM notifications WHERE kind = 'alert_assigned'")) == 1

    events = await _rows(
        ws,
        "SELECT payload FROM domain_events WHERE type = 'alert.assigned' AND subject_id = :id"
        " ORDER BY created_at",
        id=uuid.UUID(w.lot),
    )
    assert len(events) == 2  # the repeat was not an event
    assert events[0][0]["assignee_user_id"] == arjun_id
    assert events[0][0]["previous_assignee_user_id"] is None
    assert events[0][0]["permission"] == "trade:read"
    assert events[0][0]["href"] == f"/stock/lots/{w.lot}"
    assert events[1][0]["assignee_user_id"] is None
    assert events[1][0]["previous_assignee_user_id"] == arjun_id
    audit = await _rows(
        ws, "SELECT changes FROM audit_log WHERE subject_type = 'alert_state' ORDER BY created_at"
    )
    assert audit[0][0] == {"assignee_user_id": {"from": None, "to": arjun_id}}

    # Not an active member of this workspace: someone else's user or nobody.
    other = await client.put(url, json={"assignee_user_id": str(uuid.uuid4())}, headers=owner)
    assert codes(other, 422) == "assignee_not_member"


async def test_assignee_from_another_workspace_is_refused(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    w = await _world(client, ws)
    r = await client.put(
        f"{ALERTS}/{w.keys['lot']}/assignee",
        json={"assignee_user_id": str(other_ws.owner_id)},
        headers=ws.headers(),
    )
    assert codes(r, 422) == "assignee_not_member"
    assert (await _rows(ws, "SELECT count(*) FROM alert_states"))[0][0] == 0


# ---------------------------------------------------------------- AC5


async def test_ac5_permissions_per_source(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    owner = ws.headers()

    # No `trade:read` (a custom role): no feed at all.
    role = await create_role(
        client, ws, name="Settings only", permissions=["tenant:read"], hidden_fields=[]
    )
    outsider = await member_with_role(client, ws, role)
    assert (await client.get(ALERTS, headers=outsider)).status_code == 403
    assert (await client.get(f"{ALERTS}/count", headers=outsider)).status_code == 403

    # Operations has no `finance:read`: no proceeds items, and no snoozing them.
    ops = await ws.add_member(Role.OPERATIONS)
    seen = await feed(client, ops)
    kinds = {i["kind"] for i in seen["items"]}
    assert kinds == {"lot_expiring_unallocated", "registration_expiring"}
    assert seen["counts"]["total"] == 2
    lot = next(i for i in seen["items"] if i["kind"] == "lot_expiring_unallocated")
    assert [a["code"] for a in lot["actions"]] == ["open", "snooze", "assign"]
    reg = next(i for i in seen["items"] if i["kind"] == "registration_expiring")
    assert [a["code"] for a in reg["actions"]] == ["open"]  # `settings:manage` is not theirs
    denied = await client.post(f"{ALERTS}/{w.keys['passed']}/snooze", json={"days": 1}, headers=ops)
    assert denied.status_code == 403
    denied = await client.put(
        f"{ALERTS}/{w.keys['near']}/assignee",
        json={"assignee_user_id": None},
        headers=ops,
    )
    assert denied.status_code == 403
    assert (
        await client.post(
            f"{ALERTS}/{w.keys['registration']}/snooze", json={"days": 1}, headers=ops
        )
    ).status_code == 403
    assert ok(await client.post(f"{ALERTS}/{w.keys['lot']}/snooze", json={"days": 1}, headers=ops))

    # A viewer reads but can't change a lot alert; sees only the open action.
    viewer = await ws.add_member(Role.VIEWER)
    seen = await feed(client, viewer)
    assert {i["kind"] for i in seen["items"]} <= {
        "lot_expiring_unallocated",
        "registration_expiring",
    }
    for item in seen["items"]:
        assert [a["code"] for a in item["actions"]] == ["open"]
    denied = await client.post(f"{ALERTS}/{w.keys['lot']}/snooze", json={"days": 1}, headers=viewer)
    assert denied.status_code == 403
    denied = await client.delete(f"{ALERTS}/{w.keys['lot']}/snooze", headers=viewer)
    assert denied.status_code == 403

    # Finance reads proceeds with their amounts and may snooze them; it may read lots but not
    # change them (no `trade:write`). The lot is snoozed (by operations above): left out.
    finance = await ws.add_member(Role.FINANCE)
    seen = await feed(client, finance, include_snoozed="true")
    by_kind = {i["kind"]: i for i in seen["items"]}
    assert set(by_kind) == {
        "proceeds_deadline_passed",
        "proceeds_deadline_near",
        "lot_expiring_unallocated",
        "registration_expiring",
    }
    assert by_kind["proceeds_deadline_passed"]["amount"] == {
        "currency": "USD",
        "amount": "100.0000",
    }
    assert [a["code"] for a in by_kind["proceeds_deadline_passed"]["actions"]] == [
        "open",
        "snooze",
        "assign",
    ]
    assert [a["code"] for a in by_kind["lot_expiring_unallocated"]["actions"]] == ["open"]
    assert ok(
        await client.post(f"{ALERTS}/{w.keys['near']}/snooze", json={"days": 1}, headers=finance)
    )
    # The owner sees everything and may do everything (the lot was snoozed by operations above).
    owner_view = await feed(client, owner, include_snoozed="true")
    assert len(owner_view["items"]) == 4
    assert (owner_view["counts"]["total"], owner_view["counts"]["snoozed"]) == (2, 2)


# ---------------------------------------------------------------- AC6


@dataclass(frozen=True)
class InEntity(Workspace):
    """The workspace's owner working in one legal entity (`X-Entity-Id`)."""

    entity_id: str = ""

    def headers(self, subject: str | None = None) -> dict[str, str]:
        return {**super().headers(subject), "X-Entity-Id": self.entity_id}


def _in(ws: Workspace, entity_id: str) -> InEntity:
    return InEntity(
        ws.tenant_id, ws.owner_id, ws.org, ws.owner_subject, ws.sessions, entity_id=entity_id
    )


async def _lut(ws: Workspace, entity_id: str) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        s.add(
            CompanyRegistration(
                tenant_id=ws.tenant_id,
                entity_id=uuid.UUID(entity_id),
                country="IN",
                type_code="LUT",
                number="AD2703260000003",
                valid_to=date(2099, 3, 31),
                print_on_documents=False,
            )
        )


async def _limited_admin(
    client: httpx.AsyncClient, ws: Workspace, entity_id: str
) -> dict[str, str]:
    headers = await ws.add_member(Role.ADMIN)
    me = ok(await client.get(f"{API}/me", headers=headers))
    rows: Any = ok(await client.get(f"{API}/workspace/members", headers=ws.headers()))
    member = next(m for m in rows if m["user_id"] == me["user_id"])
    limited = ok(
        await client.put(
            f"{API}/workspace/members/{member['membership_id']}/entities",
            json={"entity_ids": [entity_id]},
            headers=ws.headers(),
        )
    )
    assert limited["restricted"] is True
    return headers


async def test_ac6_other_workspace_and_entity_are_404(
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
    await _lut(ws, b)
    in_a, in_b = _in(ws, a), _in(ws, b)
    m = await masters(client, ws)
    keys: dict[str, dict[str, str]] = {}
    for name, scoped in (("a", in_a), ("b", in_b)):
        cust = await customer(client, scoped)
        so = await sales_order(client, scoped, cust)
        inv = await invoice(client, scoped, so["id"], amount="100.00", issue_date="2025-01-15")
        place = await warehouse(client, scoped, f"WH-{name.upper()}")
        lot = await opening_lot(client, scoped, m.sorbitol, "100", expires=days(5), location=place)
        keys[name] = {
            "invoice": key("proceeds_deadline_passed", "invoice", inv["id"]),
            "lot": key("lot_expiring_unallocated", "lot", lot["id"]),
        }
    # Entity B also holds a registration expiring inside the 60-day window.
    reg_b = await _registration(ws, days(20), "ENTITYB001", entity_id=b)
    keys["b"]["registration"] = key("registration_expiring", "company_registration", reg_b)

    owner = ws.headers()
    everything = {i["key"] for i in (await feed(client, owner))["items"]}
    assert everything == {*keys["a"].values(), *keys["b"].values()}

    member_a = await _limited_admin(client, ws, a)
    member_b = await _limited_admin(client, ws, b)
    seen_a = await feed(client, member_a)
    assert {i["key"] for i in seen_a["items"]} == set(keys["a"].values())
    assert seen_a["counts"]["total"] == 2
    assert keys["b"]["registration"] not in {i["key"] for i in seen_a["items"]}
    assert {i["key"] for i in (await feed(client, member_b))["items"]} == set(keys["b"].values())
    assert ok(await client.get(f"{ALERTS}/count", headers=member_a))["total"] == 2

    # Entity B's alerts are 404 for the member limited to A, to snooze or to assign.
    for other in keys["b"].values():
        r = await client.post(f"{ALERTS}/{other}/snooze", json={"days": 1}, headers=member_a)
        assert codes(r, 404) == "alert_not_found"
        r = await client.put(
            f"{ALERTS}/{other}/assignee", json={"assignee_user_id": None}, headers=member_a
        )
        assert codes(r, 404) == "alert_not_found"
    assert (await _rows(ws, "SELECT count(*) FROM alert_states"))[0][0] == 0
    # Their own entity's alerts work.
    ok(await client.post(f"{ALERTS}/{keys['a']['lot']}/snooze", json={"days": 1}, headers=member_a))

    # Another workspace: an empty feed, and every key of this one is 404 with nothing written.
    theirs = other_ws.headers()
    page = await feed(client, theirs)
    assert (page["items"], page["counts"]["total"]) == ([], 0)
    for mine in (*keys["a"].values(), *keys["b"].values()):
        r = await client.post(f"{ALERTS}/{mine}/snooze", json={"days": 1}, headers=theirs)
        assert codes(r, 404) == "alert_not_found"
        r = await client.put(
            f"{ALERTS}/{mine}/assignee",
            json={"assignee_user_id": str(other_ws.owner_id)},
            headers=theirs,
        )
        assert codes(r, 404) == "alert_not_found"
        assert (await client.delete(f"{ALERTS}/{mine}/snooze", headers=theirs)).status_code == 404
    assert (await _rows(other_ws, "SELECT count(*) FROM alert_states"))[0][0] == 0
    # This workspace has only the one snooze written above.
    assert (await _rows(ws, "SELECT count(*) FROM alert_states"))[0][0] == 1
