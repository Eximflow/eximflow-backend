"""Money at risk over HTTP (#661, ADR 0701, HOM-04): the seven kinds from existing records with
totals in the base currency, the same records as the alerts feed, the two new feed kinds, the
recovered figure from the snapshot, refresh with its audit row and event, the nightly task, the
owner dashboard block, permissions, isolation between workspaces and legal entities. Synthetic
data; the clock is frozen."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.payments import IncentiveClaim, Invoice, RealisationRecord
from app.models.scrip import Scrip
from app.services.money_at_risk import MoneyAtRiskSnapshot
from tests.integration.alerts.test_alert_kinds_money_lc import (
    _accepted_lc,
    _claim,
    _forward,
    _realisation,
    _ship,
)
from tests.integration.alerts.test_alerts_api import (
    ALERTS,
    ENTITIES,
    NOW,
    TODAY,
    _ctx,
    _in,
    _lut,
    _rows,
    days,
)
from tests.integration.conftest import Workspace
from tests.integration.money.support import DASHBOARD, fx_rate
from tests.integration.payments.money_support import allocate
from tests.integration.payments.support import (
    API,
    customer,
    invoice,
    ok,
    payment,
    sales_order,
)
from tests.integration.shipments.conftest import make_shipment

pytestmark = pytest.mark.integration

MAR = f"{API}/money-at-risk"
REFRESH = f"{MAR}/refresh"
KINDS = [
    "incentive_unclaimed",
    "incentive_not_credited",
    "scrip_expiring",
    "proceeds_deadline",
    "ebrc_missing",
    "forward_cover_unused",
    "lc_presentation_closing",
    # #672: computed without a feed alert; none of this file's records is one.
    "refund_held",
    "bank_overcharge",
    # #998: from the #885 caution alert; none of this file's records is one.
    "proceeds_caution_risk",
    "scrip_sale_unpaid",  # #909
]
# The feed kind(s) each money kind reuses.
FEED_KINDS = {
    "incentive_unclaimed": ("incentive_unclaimed",),
    "incentive_not_credited": ("incentive_not_credited",),
    "scrip_expiring": ("scrip_expiring",),
    "proceeds_deadline": ("proceeds_deadline_passed", "proceeds_deadline_near"),
    "ebrc_missing": ("ebrc_missing",),
    "forward_cover_unused": ("forward_cover_maturing",),
    "lc_presentation_closing": ("lc_presentation_closing",),
}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def amounts(figure: dict[str, Any]) -> list[tuple[str, str | None, int]]:
    return [(a["currency"], a["amount"], a["count"]) for a in figure["amounts"]]


async def get(
    client: httpx.AsyncClient, headers: dict[str, str], code: int = 200, **params: Any
) -> dict[str, Any]:
    return ok(await client.get(MAR, params=params, headers=headers), code)


async def refresh(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    return ok(await client.post(REFRESH, headers=headers))


async def _scrip(
    ws: Workspace, *, expires_in: int, balance: str = "30000", status: str = "active"
) -> str:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        face = Decimal(balance) + Decimal(1000)
        row = Scrip(
            tenant_id=ws.tenant_id,
            number=f"SYN{uuid.uuid4().hex[:10].upper()}",
            pack_code="IN",
            programme_code="RODTEP",
            currency="INR",
            face_value=face,
            issued_on=days(-200),
            expires_on=days(expires_in),
            utilised_amount=Decimal(1000),
            transferred_amount=Decimal(0),
            balance_amount=Decimal(balance),
            status=status,
        )
        s.add(row)
        await s.flush()
        return str(row.id)


async def _set_scrip(ws: Workspace, scrip_id: str, **values: Any) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(update(Scrip).where(Scrip.id == uuid.UUID(scrip_id)).values(**values))


async def _set_claim(ws: Workspace, claim_id: str, **values: Any) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(IncentiveClaim).where(IncentiveClaim.id == uuid.UUID(claim_id)).values(**values)
        )


async def _unclaimed(
    ws: Workspace,
    shipment_id: str,
    *,
    expected: str = "168500",
    deadline_in: int | None = 20,
    status: str = "eligible",
    programme: str = "RODTEP",
    entity_id: uuid.UUID | None = None,
) -> str:
    claim = await _claim(ws, shipment_id, programme, status, expected=expected, entity_id=entity_id)
    if deadline_in is not None:
        await _set_claim(ws, claim, claim_deadline=days(deadline_in), deadline_source="person")
    return claim


async def _passed_invoice(client: httpx.AsyncClient, ws: Workspace, amount: str = "100.00") -> str:
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    return str((await invoice(client, ws, so["id"], amount=amount, issue_date="2025-01-15"))["id"])


async def _presentation_lc(client: httpx.AsyncClient, ws: Workspace) -> str:
    lc = await _accepted_lc(client, ws, latest_shipment_date=days(-17), expiry_date=days(4))
    await _ship(client, ws, lc["id"], days(-16))
    return str(lc["id"])


async def _seven(client: httpx.AsyncClient, ws: Workspace) -> dict[str, str]:
    """One record of each kind: three in INR, four in USD."""
    shipment = await make_shipment(client, ws)
    inv = await _passed_invoice(client, ws)
    return {
        "incentive_unclaimed": await _unclaimed(ws, shipment["id"]),
        "incentive_not_credited": await _claim(
            ws, shipment["id"], "DRAWBACK", "claimed", expected="50000"
        ),
        "scrip_expiring": await _scrip(ws, expires_in=10),
        "proceeds_deadline": inv,
        "ebrc_missing": await _realisation(
            ws, inv, realised_ago=20, deadline=days(180), amount="2500"
        ),
        "forward_cover_unused": await _forward(client, ws, maturity_in=10),
        "lc_presentation_closing": await _presentation_lc(client, ws),
    }


# ---------------------------------------------------------------- AC1


async def test_ac1_seven_kinds_with_totals_in_base(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    ids = await _seven(client, ws)
    await fx_rate(client, ws, "USD", "INR", "84", days(-2).isoformat())
    owner = ws.headers()
    d = await get(client, owner)

    assert (d["as_of"], d["base_currency"], d["missing_rates"]) == (
        TODAY.isoformat(),
        "INR",
        [],
    )
    assert [(r["currency"], r["rate"], r["rate_date"]) for r in d["rates"]] == [
        ("USD", "84.00000000", days(-2).isoformat())
    ]
    assert d["recovered_since"] == "2026-04-01"
    assert d["truncated"] is False
    by_kind = {i["kind"]: i for i in d["items"]}
    assert sorted(by_kind) == sorted(KINDS[:7])  # #672: the seven of `_seven`
    assert len(d["items"]) == 7
    expected = {
        "incentive_unclaimed": ("INR", "168500.0000", "168500.0000"),
        "incentive_not_credited": ("INR", "50000.0000", "50000.0000"),
        "scrip_expiring": ("INR", "30000.0000", "30000.0000"),
        "proceeds_deadline": ("USD", "100.0000", "8400.0000"),
        "ebrc_missing": ("USD", "2500.0000", "210000.0000"),
        "forward_cover_unused": ("USD", "40000.0000", "3360000.0000"),
        "lc_presentation_closing": ("USD", "100000.0000", "8400000.0000"),
    }
    for kind, (currency, amount, base) in expected.items():
        item = by_kind[kind]
        assert (item["currency"], item["amount"], item["base_amount"]) == (currency, amount, base)
        assert item["subject"]["id"] == ids[kind]
        assert item["key"] == f"{kind}:{item['subject']['type']}:{ids[kind]}"
        assert item["explanation"]
        assert item["suggested_action"]["label"]
        assert item["first_seen_on"] == TODAY.isoformat()  # not snapshotted yet
    # Largest base amount first.
    assert [i["kind"] for i in d["items"]][:3] == [
        "lc_presentation_closing",
        "forward_cover_unused",
        "ebrc_missing",
    ]
    proceeds = by_kind["proceeds_deadline"]
    assert proceeds["days_left"] < 0
    assert proceeds["suggested_action"]["code"] == "request_extension"
    assert proceeds["subject"]["href"] == f"/payments/invoices/{ids['proceeds_deadline']}"
    assert by_kind["incentive_unclaimed"]["suggested_action"]["code"] == "file_claim"
    assert (by_kind["scrip_expiring"]["due_on"], by_kind["scrip_expiring"]["days_left"]) == (
        days(10).isoformat(),
        10,
    )
    assert "INR 30,000.00" in by_kind["scrip_expiring"]["explanation"]

    assert amounts(d["total"]) == [("INR", "248500.0000", 3), ("USD", "142600.0000", 4)]
    assert Decimal(d["total"]["base"]) == Decimal(142600 * 84 + 248500)
    assert [k["kind"] for k in d["kinds"]] == KINDS
    assert [k["count"] for k in d["kinds"]] == [1] * 7 + [0, 0, 0, 0]
    assert all(k["label"] for k in d["kinds"])
    lc_total = next(k for k in d["kinds"] if k["kind"] == "lc_presentation_closing")["total"]
    assert (amounts(lc_total), lc_total["base"]) == (
        [("USD", "100000.0000", 1)],
        "8400000.0000",
    )
    # Nothing snapshotted yet: nothing recovered.
    assert d["recovered"] == {"amounts": [], "base": "0.0000", "missing_rates": []}

    # Only some kinds: the other kinds' totals are zero.
    only = await get(client, owner, kind=["scrip_expiring", "ebrc_missing"])
    assert sorted(i["kind"] for i in only["items"]) == ["ebrc_missing", "scrip_expiring"]
    assert [k["count"] for k in only["kinds"]] == [0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 0]
    assert (await client.get(MAR, params={"kind": "nope"}, headers=owner)).status_code == 422


async def test_ac1_missing_rate(client: httpx.AsyncClient, ws: Workspace) -> None:
    await _seven(client, ws)
    d = await get(client, ws.headers())
    assert d["missing_rates"] == ["USD"]
    assert d["rates"] == []
    assert d["total"]["base"] is None
    assert d["total"]["missing_rates"] == ["USD"]
    usd = [i for i in d["items"] if i["currency"] == "USD"]
    inr = [i for i in d["items"] if i["currency"] == "INR"]
    assert len(usd) == 4
    assert all(i["base_amount"] is None for i in usd)
    assert all(i["base_amount"] == i["amount"] for i in inr)
    # Lines with a base amount first, then the rest by their own amount.
    assert [i["currency"] for i in d["items"]] == ["INR"] * 3 + ["USD"] * 4
    assert [i["amount"] for i in usd] == [
        "100000.0000",
        "40000.0000",
        "2500.0000",
        "100.0000",
    ]


# ---------------------------------------------------------------- AC2


async def test_ac2_same_records_as_the_feed(client: httpx.AsyncClient, ws: Workspace) -> None:
    await _seven(client, ws)
    # Records that are not money at risk: a fully received claim, a used scrip, a fully
    # utilised forward, a paid invoice, zero expected, no currency.
    shipment = await make_shipment(client, ws)
    absent = {
        await _claim(ws, shipment["id"], "EPCG", "received", claimed="500", received="500"),
        await _scrip(ws, expires_in=10, balance="0", status="used"),
        await _forward(client, ws, maturity_in=10, status="utilised", balance="0"),
        await _claim(ws, shipment["id"], "ZEROAMT", "eligible", expected="0"),
        await _claim(ws, shipment["id"], "NOCURRENCY", "eligible", currency=None),
    }
    paid = await _passed_invoice(client, ws)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Invoice)
            .where(Invoice.id == uuid.UUID(paid))
            .values(
                status="paid",
                settled_amount=Invoice.total_amount
                + Invoice.debited_amount
                - Invoice.credited_amount,
                outstanding_amount=0,
            )
        )
    absent.add(paid)
    await fx_rate(client, ws, "USD", "INR", "84", days(-2).isoformat())

    owner = ws.headers()
    d = await get(client, owner)
    feed = ok(await client.get(ALERTS, params={"limit": 200}, headers=owner))
    for kind, feed_kinds in FEED_KINDS.items():
        mine = {(i["subject"]["type"], i["subject"]["id"]) for i in d["items"] if i["kind"] == kind}
        theirs = {
            (i["subject"]["type"], i["subject"]["id"])
            for i in feed["items"]
            if i["kind"] in feed_kinds
        }
        assert mine == theirs, kind
    # The key is the alert's with the money kind: `<feed kind>` → `<money kind>` (proceeds: both
    # the passed and the near kind map to `proceeds_deadline`).
    keys = {i["key"] for i in d["items"]}
    expected_keys = set()
    for i in feed["items"]:
        for kind, feed_kinds in FEED_KINDS.items():
            if i["kind"] in feed_kinds:
                expected_keys.add(i["key"].replace(f"{i['kind']}:", f"{kind}:", 1))
    assert keys == expected_keys
    assert not absent & {i["subject"]["id"] for i in d["items"]}
    # Ordered by base amount, largest first.
    bases = [Decimal(i["base_amount"]) for i in d["items"]]
    assert bases == sorted(bases, reverse=True)


# ---------------------------------------------------------------- AC3


async def test_ac3_new_kinds_in_the_alerts_feed(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await make_shipment(client, ws)
    claim = await _unclaimed(ws, shipment["id"], expected="1200", deadline_in=20)
    blocked = await _unclaimed(
        ws, shipment["id"], expected="300", deadline_in=None, status="blocked", programme="ROSCTL"
    )
    late = await _unclaimed(ws, shipment["id"], expected="50", deadline_in=-1, programme="DRAWBACK")
    scrip = await _scrip(ws, expires_in=10, balance="7000")
    later = await _scrip(ws, expires_in=60, balance="10")
    await _scrip(ws, expires_in=91, balance="10")  # outside the 90-day window
    owner = ws.headers()

    page = ok(
        await client.get(
            ALERTS, params={"kind": ["incentive_unclaimed", "scrip_expiring"]}, headers=owner
        )
    )
    by_id = {i["subject"]["id"]: i for i in page["items"]}
    assert set(by_id) == {claim, blocked, late, scrip, later}
    item = by_id[claim]
    assert item["key"] == f"incentive_unclaimed:incentive_claim:{claim}"
    assert (item["kind"], item["severity"]) == ("incentive_unclaimed", "warning")
    assert item["amount"] == {"currency": "INR", "amount": "1200.0000"}
    assert item["subject"]["href"] == f"/payments/incentives?id={claim}"
    assert shipment["ref"] in item["subject"]["ref"]
    assert item["due_on"] == days(20).isoformat()
    assert by_id[blocked]["severity"] == "info"
    assert "Blocked" in by_id[blocked]["message"]
    assert by_id[late]["severity"] == "critical"
    s = by_id[scrip]
    assert s["key"] == f"scrip_expiring:scrip:{scrip}"
    assert (s["severity"], s["days_left"]) == ("critical", 10)
    assert s["amount"] == {"currency": "INR", "amount": "7000.0000"}
    assert s["subject"]["href"] == "/payments/incentives/scrips"
    assert by_id[later]["severity"] == "warning"

    # The money list suggests clearing the blocker for the blocked claim.
    d = await get(client, owner)
    action = {i["subject"]["id"]: i["suggested_action"]["code"] for i in d["items"]}
    assert (action[claim], action[blocked], action[scrip]) == (
        "file_claim",
        "clear_blocker",
        "use_or_transfer_scrip",
    )

    # Operations has no finance access: neither kind.
    ops = await ws.add_member(Role.OPERATIONS)
    seen = ok(await client.get(ALERTS, headers=ops))
    assert not {i["kind"] for i in seen["items"]} & {"incentive_unclaimed", "scrip_expiring"}


# ---------------------------------------------------------------- AC4


async def _table(ws: Workspace) -> dict[str, tuple[Any, ...]]:
    rows = await _rows(
        ws,
        "SELECT item_key, kind, currency, first_amount, last_amount, first_seen_on,"
        " last_seen_on, resolved_on, resolution, recovered_amount, updated_at"
        " FROM money_at_risk_items",
    )
    return {r[0]: tuple(r[1:]) for r in rows}


async def test_ac4_recovered_lost_and_reopened(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await make_shipment(client, ws)
    claim = await _claim(ws, shipment["id"], "DRAWBACK", "claimed", expected="50000")
    scrip = await _scrip(ws, expires_in=10, balance="9000")
    owner = ws.headers()
    claim_key = f"incentive_not_credited:incentive_claim:{claim}"
    scrip_key = f"scrip_expiring:scrip:{scrip}"

    first = await refresh(client, owner)
    assert {i["key"] for i in first["items"]} == {claim_key, scrip_key}
    rows = await _table(ws)
    assert set(rows) == {claim_key, scrip_key}
    assert rows[claim_key][:8] == (
        "incentive_not_credited",
        "INR",
        Decimal("50000.0000"),
        Decimal("50000.0000"),
        TODAY,
        TODAY,
        None,
        None,
    )

    # The claim is received in full; the scrip lapses.
    await _set_claim(
        ws, claim, status="received", claimed_amount=Decimal(50000), received_amount=Decimal(50000)
    )
    await _set_scrip(ws, scrip, status="expired")
    second = await refresh(client, owner)
    assert second["items"] == []
    rows = await _table(ws)
    assert rows[claim_key][6:9] == (TODAY, "recovered", Decimal("50000.0000"))
    assert rows[scrip_key][6:9] == (TODAY, "lost", None)
    assert amounts(second["recovered"]) == [("INR", "50000.0000", 1)]
    assert second["recovered"]["base"] == "50000.0000"
    assert (await get(client, owner))["recovered"] == second["recovered"]

    # Running it again changes nothing.
    before = await _table(ws)
    await refresh(client, owner)
    assert await _table(ws) == before

    # The scrip's expiry is put right: produced again, its row reopens.
    await _set_scrip(ws, scrip, status="active")
    third = await refresh(client, owner)
    assert [i["key"] for i in third["items"]] == [scrip_key]
    rows = await _table(ws)
    assert rows[scrip_key][6:9] == (None, None, None)
    assert third["items"][0]["first_seen_on"] == TODAY.isoformat()
    # The recovered claim stays recovered.
    assert amounts(third["recovered"]) == [("INR", "50000.0000", 1)]


# ---------------------------------------------------------------- AC5


async def test_ac5_refresh_and_nightly_snapshot(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await _seven(client, ws)
    owner = ws.headers()
    body = await refresh(client, owner)
    assert len(body["items"]) == 7

    audits = await _rows(
        ws,
        "SELECT action, subject_id, actor_type FROM audit_log WHERE subject_type = 'money_at_risk'",
    )
    assert [(a[0], str(a[1]), a[2]) for a in audits] == [("update", str(ws.tenant_id), "human")]
    events = await _rows(
        ws,
        "SELECT payload, actor_type FROM domain_events WHERE type = 'money_at_risk.refreshed'",
    )
    assert len(events) == 1
    assert events[0][0] == {"items": 7, "recovered": 0, "lost": 0}
    first = await _table(ws)
    assert set(first) == {i["key"] for i in body["items"]}

    # The nightly task body, called directly: the same rows, one more event (system), no audit.
    await _set_scrip(
        ws,
        ids["scrip_expiring"],
        status="used",
        balance_amount=Decimal(0),
        utilised_amount=Decimal(31000),
    )
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    report = await MoneyAtRiskSnapshot(ws.sessions).snapshot_tenant(ctx, now=NOW)
    assert (report.items, report.recovered, report.lost) == (6, 1, 0)
    after = await _table(ws)
    assert set(after) == set(first)
    scrip_key = f"scrip_expiring:scrip:{ids['scrip_expiring']}"
    assert after[scrip_key][7:9] == ("recovered", Decimal("30000.0000"))
    events = await _rows(
        ws,
        "SELECT payload, actor_type FROM domain_events WHERE type = 'money_at_risk.refreshed'"
        " ORDER BY created_at",
    )
    assert [(e[0], e[1]) for e in events][1:] == [
        ({"items": 6, "recovered": 1, "lost": 0}, "system")
    ]
    assert (await _rows(ws, "SELECT count(*) FROM audit_log WHERE subject_type = 'money_at_risk'"))[
        0
    ][0] == 1
    # A second nightly run changes nothing.
    await MoneyAtRiskSnapshot(ws.sessions).snapshot_tenant(ctx, now=NOW)
    assert await _table(ws) == after


# ---------------------------------------------------------------- AC6


async def test_ac6_dashboard_block(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await _seven(client, ws)
    await fx_rate(client, ws, "USD", "INR", "84", days(-2).isoformat())
    owner = ws.headers()
    await refresh(client, owner)
    await _set_scrip(
        ws,
        ids["scrip_expiring"],
        status="used",
        balance_amount=Decimal(0),
        utilised_amount=Decimal(31000),
    )
    risk = await refresh(client, owner)

    d = ok(await client.get(DASHBOARD, headers=owner))
    block = d["money_at_risk"]
    assert block["total"] == risk["total"]
    assert block["recovered"] == risk["recovered"]
    assert amounts(block["recovered"]) == [("INR", "30000.0000", 1)]
    assert (block["count"], block["href"]) == (6, "/money-at-risk")
    assert "USD" in {r["currency"] for r in d["rates"]}

    ops = await ws.add_member(Role.OPERATIONS)
    hidden = ok(await client.get(DASHBOARD, headers=ops))
    assert hidden["amounts_visible"] is False
    assert hidden["money_at_risk"] is None


# ---------------------------------------------------------------- AC7


async def _limited(
    client: httpx.AsyncClient, ws: Workspace, entity_id: str, role: Role
) -> dict[str, str]:
    """A member of `role` limited to one legal entity (as `_limited_admin`)."""
    headers = await ws.add_member(role)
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


async def test_ac7_permissions_tenant_and_entity_scope(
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
    subjects: dict[str, set[str]] = {}
    for name, entity in (("a", a), ("b", b)):
        scoped = _in(ws, entity)
        shipment = await make_shipment(client, scoped)
        subjects[name] = {
            await _claim(
                ws,
                shipment["id"],
                "RODTEP",
                "claimed",
                expected="100",
                entity_id=uuid.UUID(entity),
            ),
            await _passed_invoice(client, scoped),
            await _presentation_lc(client, scoped),
        }
    scrip = await _scrip(ws, expires_in=10)
    forward = await _forward(client, ws, maturity_in=10)
    owner = ws.headers()
    await refresh(client, owner)

    everything = {i["subject"]["id"] for i in (await get(client, owner))["items"]}
    assert subjects["a"] | subjects["b"] | {scrip, forward} <= everything

    # Operations and viewers can't read it; a viewer can't refresh it.
    ops = await ws.add_member(Role.OPERATIONS)
    assert (await client.get(MAR, headers=ops)).status_code == 403
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.post(REFRESH, headers=viewer)).status_code == 403
    assert (await client.post(REFRESH, headers=ops)).status_code == 403

    # A member limited to entity A: A's claims, invoices and LCs; no scrips, no forwards; no
    # recovered figure (the history is workspace-wide).
    member_a = await _limited(client, ws, a, Role.FINANCE)
    mine = await get(client, member_a)
    seen = {i["subject"]["id"] for i in mine["items"]}
    assert subjects["a"] <= seen
    assert not seen & (subjects["b"] | {scrip, forward})
    assert not {i["kind"] for i in mine["items"]} & {"scrip_expiring", "forward_cover_unused"}
    assert mine["recovered"] is None
    # Their refresh keeps the workspace-wide snapshot whole (nothing of B's is resolved).
    rows_before = await _table(ws)
    ok(await client.post(REFRESH, headers=member_a))
    assert await _table(ws) == rows_before

    # Another workspace: nothing, a zero total, and its refresh never touches these rows.
    theirs = other_ws.headers()
    other = await get(client, theirs)
    assert other["items"] == []
    assert other["total"]["amounts"] == []
    assert Decimal(other["total"]["base"]) == 0
    assert all(k["count"] == 0 for k in other["kinds"])
    other_refreshed = await refresh(client, theirs)
    assert other_refreshed["items"] == []
    assert await _table(ws) == rows_before
    assert await _table(other_ws) == {}


# ---------------------------------------------------------------- one recovery per money (review)


async def test_paid_invoice_then_completed_record_counts_once(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    inv = str((await invoice(client, ws, so["id"], amount="100.00", issue_date="2025-01-15"))["id"])
    owner = ws.headers()
    await refresh(client, owner)
    invoice_key = f"proceeds_deadline:invoice:{inv}"
    assert invoice_key in await _table(ws)

    # Paid in full: the invoice's item is recovered; the realisation record opened for the same
    # money (its deadline passed) is now the proceeds item.
    paid = await payment(client, ws, "100.00", payer_party_id=cust, value_date="2027-02-20")
    await allocate(client, ws, paid["id"], inv, "100.00")
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        records = (
            (
                await s.execute(
                    select(RealisationRecord.id).where(
                        RealisationRecord.invoice_id == uuid.UUID(inv)
                    )
                )
            )
            .scalars()
            .all()
        )
        if records:
            await s.execute(
                update(RealisationRecord)
                .where(RealisationRecord.id.in_(records))
                .values(deadline=days(-3), status="open")
            )
    if not records:
        await _realisation(ws, inv, realised_ago=3, deadline=days(-3), amount="100")
    second = await refresh(client, owner)
    rows = await _table(ws)
    assert rows[invoice_key][7:9] == ("recovered", Decimal("100.0000"))
    record_keys = [k for k in rows if k.startswith("proceeds_deadline:realisation:")]
    assert len(record_keys) >= 1
    assert all(rows[k][7] is None for k in record_keys)
    assert amounts(second["recovered"]) == [("USD", "100.0000", 1)]

    # The record completes: its item is cleared, not counted a second time.
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(RealisationRecord)
            .where(RealisationRecord.invoice_id == uuid.UUID(inv))
            .values(status="complete", completed_at=NOW)
        )
    third = await refresh(client, owner)
    rows = await _table(ws)
    assert all(rows[k][7:9] == ("cleared", None) for k in record_keys)
    assert amounts(third["recovered"]) == [("USD", "100.0000", 1)]
