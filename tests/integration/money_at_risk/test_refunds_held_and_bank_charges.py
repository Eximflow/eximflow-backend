"""Money at risk #672 over HTTP: IGST refunds held (an automatic refund still unpaid 30 days after
the shipping bill), bank charges above the agreed tariff, the tariffs API, the snapshot's
recovered/lost/cleared for the two kinds, totals, filters, the owner dashboard, permissions and
isolation between workspaces and legal entities. Clock frozen at 2026-12-09; IN workspace, base
INR; synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.payments import IncentiveClaim, PaymentReceived
from tests.integration.access.test_bank_accounts import company_account
from tests.integration.alerts.test_alert_kinds_money_lc import _claim
from tests.integration.alerts.test_alerts_api import ENTITIES, _ctx, _in, _lut, _rows
from tests.integration.conftest import Workspace
from tests.integration.money.support import DASHBOARD, fx_rate
from tests.integration.money_at_risk.test_money_at_risk_api import (
    MAR,
    REFRESH,
    _limited,
    _table,
    amounts,
)
from tests.integration.payments.support import API, if_match, ok, payment, post
from tests.integration.shipments.conftest import make_shipment

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)
TODAY = NOW.date()
BANK = f"{API}/bank-accounts"
NINE = [
    "incentive_unclaimed",
    "incentive_not_credited",
    "scrip_expiring",
    "proceeds_deadline",
    "ebrc_missing",
    "forward_cover_unused",
    "lc_presentation_closing",
    "refund_held",
    "bank_overcharge",
    # #998: from the #885 caution alert; none of this file's records is one.
    "proceeds_caution_risk",
    "scrip_sale_unpaid",  # #909
]
TARIFF: dict[str, Any] = {
    "currency": "USD",
    "flat_amount": "10.00",
    "percent": "0.1000",
    "min_amount": "15.00",
    "max_amount": "50.00",
    "tax_percent": "18.00",
    "effective_from": "2026-11-01",
    "notes": "Inward remittance charges per bank letter 2026-10",
}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def tariffs_url(account_id: str) -> str:
    return f"{BANK}/{account_id}/charge-tariffs"


async def mar(client: httpx.AsyncClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    return ok(await client.get(MAR, params=params, headers=headers))


async def snapshot(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    return ok(await client.post(REFRESH, headers=headers))


def of_kind(d: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [i for i in d["items"] if i["kind"] == kind]


async def _set_claim(ws: Workspace, claim_id: str, **values: Any) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(IncentiveClaim).where(IncentiveClaim.id == uuid.UUID(claim_id)).values(**values)
        )


async def _set_payment(ws: Workspace, payment_id: str, **values: Any) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(PaymentReceived)
            .where(PaymentReceived.id == uuid.UUID(payment_id))
            .values(**values)
        )


async def igst_claim(
    client: httpx.AsyncClient,
    ws: Workspace,
    declared_on: date,
    *,
    status: str = "eligible",
    programme: str = "IGST_REFUND",
    amount: str = "18450",
    entity_id: uuid.UUID | None = None,
    headers_ws: Workspace | None = None,
) -> str:
    """A refund claim as #703 opens it from a filed shipping bill: claimed amount from the
    declaration, the shipping bill's number and date."""
    shipment = await make_shipment(client, headers_ws or ws)
    claim = await _claim(
        ws,
        shipment["id"],
        programme,
        status,
        expected=amount,
        claimed=amount,
        entity_id=entity_id,
    )
    await _set_claim(
        ws,
        claim,
        declaration_ref="4123456",
        declaration_date=declared_on,
        claimed_amount_source="declaration",
    )
    return claim


async def account(
    client: httpx.AsyncClient, ws: Workspace, label: str = "USD current a/c", **kw: Any
) -> str:
    body = company_account(label=label, **kw)
    return str((await post(client, BANK, body, ws.headers()))["id"])


async def receipt(
    client: httpx.AsyncClient,
    ws: Workspace,
    account_id: str,
    value_date: str,
    charges: str,
    *,
    amount: str = "10000.00",
    ref: str | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    body: dict[str, Any] = {
        "value_date": value_date,
        "bank_account_id": account_id,
        "bank_charges": charges,
    }
    if ref is not None:
        body["bank_reference"] = ref
    return str((await payment(client, ws, amount, headers=headers, **body))["id"])


# ---------------------------------------------------------------- AC1


async def test_ac1_refund_held(client: httpx.AsyncClient, ws: Workspace) -> None:
    held = await igst_claim(client, ws, date(2026, 10, 20))
    young = await igst_claim(client, ws, date(2026, 11, 20))
    blocked = await igst_claim(client, ws, date(2026, 10, 20), status="blocked")
    await _set_claim(
        ws, blocked, blockers=[{"code": "egm", "message": "EGM not filed", "action": "file"}]
    )
    eligible_with_blocker = await igst_claim(client, ws, date(2026, 10, 20))
    await _set_claim(
        ws,
        eligible_with_blocker,
        blockers=[{"code": "egm", "message": "EGM not filed", "action": "file"}],
    )
    rodtep = await igst_claim(client, ws, date(2026, 10, 20), programme="RODTEP")

    d = await mar(client, ws.headers())
    items = of_kind(d, "refund_held")
    assert [i["subject"]["id"] for i in items] == [held]
    item = items[0]
    assert (item["currency"], item["amount"], item["base_amount"]) == (
        "INR",
        "18450.0000",
        "18450.0000",
    )
    assert (item["due_on"], item["days_left"]) == ("2026-11-19", -20)
    assert item["key"] == f"refund_held:incentive_claim:{held}"
    assert item["kind_label"] == "Refunds held"
    assert item["suggested_action"] == {
        "code": "follow_up_refund",
        "label": "Follow up the refund",
    }
    assert item["subject"]["type"] == "incentive_claim"
    assert item["subject"]["href"] == f"/payments/incentives?id={held}"
    assert item["subject"]["ref"].startswith("IGST refund on exports · ")
    assert item["explanation"] == (
        "IGST refund on exports of INR 18,450.00 on 4123456 is still unpaid 50 days after the "
        "export. Check its status with the tax authority and record what you find."
    )
    # One item per claim: the held claim has no incentive item.
    held_kinds = {i["kind"] for i in d["items"] if i["subject"]["id"] == held}
    assert held_kinds == {"refund_held"}
    # The young, blocked and RoDTEP claims stay what #661 lists them as.
    for other in (young, blocked, eligible_with_blocker, rodtep):
        kinds = {i["kind"] for i in d["items"] if i["subject"]["id"] == other}
        assert "refund_held" not in kinds
        assert kinds <= {"incentive_unclaimed", "incentive_not_credited"}
    assert {i["kind"] for i in d["items"] if i["subject"]["id"] == young} == {"incentive_unclaimed"}
    counts = {k["kind"]: k["count"] for k in d["kinds"]}
    assert counts["refund_held"] == 1
    assert [k["kind"] for k in d["kinds"]] == NINE

    # Filtered to the incentive kinds only, the held claim is still listed once (not as
    # "not claimed").
    only = await mar(client, ws.headers(), kind=["incentive_unclaimed"])
    assert held not in {i["subject"]["id"] for i in only["items"]}
    assert young in {i["subject"]["id"] for i in only["items"]}

    # A claimed (sent) refund that is still unpaid is held too; received short is not.
    claimed = await igst_claim(client, ws, date(2026, 10, 1), status="claimed")
    short = await igst_claim(client, ws, date(2026, 10, 1), status="received")
    await _set_claim(ws, short, received_amount=Decimal(1000))
    d = await mar(client, ws.headers())
    held_ids = {i["subject"]["id"] for i in of_kind(d, "refund_held")}
    assert held_ids == {held, claimed}
    assert {i["kind"] for i in d["items"] if i["subject"]["id"] == short} == {
        "incentive_not_credited"
    }


# ---------------------------------------------------------------- AC2


async def test_ac2_refund_recovered_and_lost(client: httpx.AsyncClient, ws: Workspace) -> None:
    held = await igst_claim(client, ws, date(2026, 10, 20))
    other = await igst_claim(client, ws, date(2026, 10, 10), amount="7200")
    owner = ws.headers()
    first = await snapshot(client, owner)
    assert {i["subject"]["id"] for i in of_kind(first, "refund_held")} == {held, other}
    rows = await _table(ws)
    held_key = f"refund_held:incentive_claim:{held}"
    other_key = f"refund_held:incentive_claim:{other}"
    assert rows[held_key][0:4] == (
        "refund_held",
        "INR",
        Decimal("18450.0000"),
        Decimal("18450.0000"),
    )
    # The claims' incentive items were never snapshotted (one item per claim).
    assert f"incentive_unclaimed:incentive_claim:{held}" not in rows

    await _set_claim(ws, held, status="received", received_amount=Decimal("18450"))
    await _set_claim(ws, other, status="rejected")
    second = await snapshot(client, owner)
    rows = await _table(ws)
    assert rows[held_key][7:9] == ("recovered", Decimal("18450.0000"))
    assert rows[other_key][7:9] == ("lost", None)
    assert amounts(second["recovered"]) == [("INR", "18450.0000", 1)]
    assert of_kind(second, "refund_held") == []


# ---------------------------------------------------------------- AC3


async def test_ac3_tariffs_api(client: httpx.AsyncClient, ws: Workspace) -> None:
    acc = await account(client, ws)
    finance = await ws.add_member(Role.FINANCE)
    created = await post(client, tariffs_url(acc), TARIFF, finance)
    assert {k: created[k] for k in TARIFF} == {
        "currency": "USD",
        "flat_amount": "10.0000",
        "percent": "0.1000",
        "min_amount": "15.0000",
        "max_amount": "50.0000",
        "tax_percent": "18.0000",
        "effective_from": "2026-11-01",
        "notes": TARIFF["notes"],
    }
    assert (created["bank_account_id"], created["version"], created["archived_at"]) == (
        acc,
        1,
        None,
    )
    tid = created["id"]
    audits = await _rows(
        ws,
        "SELECT action FROM audit_log WHERE subject_type = 'bank_charge_tariff'"
        " AND subject_id = :i",
        i=uuid.UUID(tid),
    )
    assert len(audits) == 1
    events = await _rows(
        ws,
        "SELECT type FROM domain_events WHERE subject_id = :i AND type LIKE 'bank_charge_tariff.%'",
        i=uuid.UUID(tid),
    )
    assert [e[0] for e in events] == ["bank_charge_tariff.created"]
    listed = ok(await client.get(tariffs_url(acc), headers=finance))
    assert [t["id"] for t in listed] == [tid]

    # Not later than the live one: 409 tariff_not_latest (same date too).
    for start in ("2026-10-01", "2026-11-01"):
        r = await client.post(
            tariffs_url(acc), json={**TARIFF, "effective_from": start}, headers=finance
        )
        assert r.status_code == 409, r.text
        assert r.json()["details"]["code"] == "tariff_not_latest"
    # Another currency is independent; a later one is fine.
    eur = await post(client, tariffs_url(acc), {**TARIFF, "currency": "EUR"}, finance)
    later = await post(
        client, tariffs_url(acc), {**TARIFF, "effective_from": "2026-12-01"}, finance
    )
    listed = ok(await client.get(tariffs_url(acc), headers=finance))
    assert [t["id"] for t in listed] == [eur["id"], later["id"], tid]

    # Archive: a stale If-Match fails as update_bank_account does; the right one archives.
    stale = await client.delete(f"{tariffs_url(acc)}/{later['id']}", headers=if_match(finance, 7))
    assert stale.status_code == 412, stale.text
    gone = await client.delete(f"{tariffs_url(acc)}/{later['id']}", headers=if_match(finance, 1))
    assert gone.status_code == 204, gone.text
    again = await client.delete(f"{tariffs_url(acc)}/{later['id']}", headers=if_match(finance, 2))
    assert again.status_code == 409, again.text
    assert again.json()["details"]["code"] == "already_archived"
    listed = ok(await client.get(tariffs_url(acc), headers=finance))
    assert later["id"] not in {t["id"] for t in listed}
    # Archived tariffs are for owners and admins (#1014): finance gets 403.
    denied = await client.get(
        tariffs_url(acc), params={"include_archived": "true"}, headers=finance
    )
    assert denied.status_code == 403, denied.text
    every = ok(
        await client.get(
            tariffs_url(acc), params={"include_archived": "true"}, headers=ws.headers()
        )
    )
    archived = next(t for t in every if t["id"] == later["id"])
    assert archived["archived_at"] is not None
    assert archived["version"] == 2
    events = await _rows(
        ws,
        "SELECT type FROM domain_events WHERE subject_id = :i AND type LIKE 'bank_charge_tariff.%'",
        i=uuid.UUID(later["id"]),
    )
    assert sorted(e[0] for e in events) == [
        "bank_charge_tariff.archived",
        "bank_charge_tariff.created",
    ]
    audits = await _rows(
        ws,
        "SELECT action FROM audit_log WHERE subject_type = 'bank_charge_tariff'"
        " AND subject_id = :i",
        i=uuid.UUID(later["id"]),
    )
    assert len(audits) == 2
    # Archived, the same start date may be added again.
    await post(client, tariffs_url(acc), {**TARIFF, "effective_from": "2026-12-01"}, finance)

    # Unknown tariff, unknown account.
    r = await client.delete(f"{tariffs_url(acc)}/{uuid.uuid4()}", headers=if_match(finance, 1))
    assert r.status_code == 404, r.text
    r = await client.get(tariffs_url(str(uuid.uuid4())), headers=finance)
    assert r.status_code == 404, r.text

    # An archived account takes no tariff.
    closed = await account(client, ws, label="USD old a/c")
    r = await client.delete(f"{BANK}/{closed}", headers=if_match(ws.headers(), 1))
    assert r.status_code == 204, r.text
    r = await client.post(tariffs_url(closed), json=TARIFF, headers=finance)
    assert r.status_code == 409, r.text
    assert r.json()["details"]["code"] == "bank_account_archived"


# ---------------------------------------------------------------- AC4


async def test_ac4_bank_overcharge(client: httpx.AsyncClient, ws: Workspace) -> None:
    owner = ws.headers()
    acc = await account(client, ws)
    tariff = await post(client, tariffs_url(acc), TARIFF, owner)
    over = await receipt(client, ws, acc, "2026-11-15", "45.00", ref="IRM-0098812")
    within = await receipt(client, ws, acc, "2026-11-16", "20.00")
    no_account = await receipt(client, ws, acc, "2026-11-17", "45.00")
    await _set_payment(ws, no_account, bank_account_id=None)
    in_eur = await receipt(client, ws, acc, "2026-11-18", "45.00")
    await _set_payment(ws, in_eur, currency="EUR")
    before_tariff = await receipt(client, ws, acc, "2026-10-25", "45.00")
    # A second account with a tariff since January: the 90-day window, at its edge.
    acc2 = await account(client, ws, label="USD collections a/c")
    await post(client, tariffs_url(acc2), {**TARIFF, "effective_from": "2026-01-01"}, owner)
    too_old = await receipt(client, ws, acc2, "2026-09-09", "45.00")
    edge = await receipt(client, ws, acc2, "2026-09-10", "45.00")

    d = await mar(client, owner)
    items = {i["subject"]["id"]: i for i in of_kind(d, "bank_overcharge")}
    assert set(items) == {over, edge}
    for absent in (within, no_account, in_eur, before_tariff, too_old):
        assert absent not in items
    item = items[over]
    assert (item["currency"], item["amount"], item["due_on"]) == (
        "USD",
        "21.3500",
        "2027-02-13",
    )
    assert item["key"] == f"bank_overcharge:payment:{over}"
    assert item["kind_label"] == "Bank charges above tariff"
    assert item["suggested_action"] == {
        "code": "dispute_bank_charges",
        "label": "Ask the bank to refund the excess",
    }
    assert item["subject"] == {
        "type": "payment",
        "id": over,
        "ref": "IRM-0098812",
        "href": "/payments/receipts",
    }
    assert item["explanation"] == (
        "USD current a/c kept USD 45.00 on the receipt of 15 Nov 2026; your agreed tariff "
        "allows USD 23.65. Ask the bank to refund USD 21.35."
    )
    assert items[edge]["subject"]["ref"] == "Receipt 10 Sep 2026"
    assert items[edge]["due_on"] == "2026-12-09"

    # Snapshot, archive the tariff, snapshot again: the row is cleared (no bank refund record).
    await snapshot(client, owner)
    key = f"bank_overcharge:payment:{over}"
    assert (await _table(ws))[key][7] is None
    r = await client.delete(f"{tariffs_url(acc)}/{tariff['id']}", headers=if_match(owner, 1))
    assert r.status_code == 204, r.text
    after = await snapshot(client, owner)
    assert over not in {i["subject"]["id"] for i in of_kind(after, "bank_overcharge")}
    assert (await _table(ws))[key][7:9] == ("cleared", None)


# ---------------------------------------------------------------- AC5


async def test_ac5_totals_dashboard_and_filter(client: httpx.AsyncClient, ws: Workspace) -> None:
    owner = ws.headers()
    held = await igst_claim(client, ws, date(2026, 10, 20))
    acc = await account(client, ws)
    await post(client, tariffs_url(acc), TARIFF, owner)
    over = await receipt(client, ws, acc, "2026-11-15", "45.00")
    await fx_rate(client, ws, "USD", "INR", "84.10", "2026-12-08")

    d = await mar(client, owner)
    assert {(i["kind"], i["subject"]["id"]) for i in d["items"]} == {
        ("refund_held", held),
        ("bank_overcharge", over),
    }
    assert amounts(d["total"]) == [("INR", "18450.0000", 1), ("USD", "21.3500", 1)]
    # 18,450 + 21.35 x 84.10 = 20,245.535, rounded to the base currency's minor unit.
    assert d["total"]["base"] == "20245.5400"
    by_kind = {i["kind"]: i for i in d["items"]}
    assert by_kind["bank_overcharge"]["base_amount"] == "1795.5400"  # #661 rounds base to 2 dp
    assert [k["kind"] for k in d["kinds"]] == NINE
    assert [k["count"] for k in d["kinds"]] == [0] * 7 + [1, 1, 0, 0]
    assert next(k for k in d["kinds"] if k["kind"] == "bank_overcharge")["label"] == (
        "Bank charges above tariff"
    )

    only = await mar(client, owner, kind=["bank_overcharge"])
    assert [i["subject"]["id"] for i in only["items"]] == [over]
    assert [k["count"] for k in only["kinds"]] == [0] * 8 + [1, 0, 0]

    dash = ok(await client.get(DASHBOARD, headers=owner))
    assert dash["money_at_risk"]["total"] == d["total"]
    assert dash["money_at_risk"]["count"] == 2


# ---------------------------------------------------------------- AC6


async def test_ac6_permissions_tenant_and_entity_scope(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    owner = ws.headers()
    entities = ok(await client.get(ENTITIES, headers=owner))["items"]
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
            headers=owner,
        ),
        201,
    )["id"]
    await _lut(ws, b)
    made: dict[str, dict[str, str]] = {}
    for name, entity in (("a", a), ("b", b)):
        scoped = _in(ws, entity)
        acc = await account(client, ws, label=f"USD {name}", entity_id=entity)
        await post(client, tariffs_url(acc), TARIFF, owner)
        made[name] = {
            "account": acc,
            "claim": await igst_claim(
                client,
                ws,
                date(2026, 10, 20),
                entity_id=uuid.UUID(entity),
                headers_ws=scoped,
            ),
            "receipt": await receipt(
                client, ws, acc, "2026-11-15", "45.00", headers=scoped.headers()
            ),
        }
    everything = await mar(client, owner)
    held_ids = {i["subject"]["id"] for i in of_kind(everything, "refund_held")}
    charged_ids = {i["subject"]["id"] for i in of_kind(everything, "bank_overcharge")}
    assert held_ids == {made["a"]["claim"], made["b"]["claim"]}
    assert charged_ids == {made["a"]["receipt"], made["b"]["receipt"]}

    # Roles: operations can't read tariffs; an admin (no finance:write) can't write them.
    url = tariffs_url(made["a"]["account"])
    ops = await ws.add_member(Role.OPERATIONS)
    assert (await client.get(url, headers=ops)).status_code == 403
    assert (await client.get(MAR, headers=ops)).status_code == 403
    admin = await ws.add_member(Role.ADMIN)
    r = await client.post(url, json={**TARIFF, "effective_from": "2026-12-01"}, headers=admin)
    assert r.status_code == 403, r.text
    tariff_id = ok(await client.get(url, headers=owner))[0]["id"]
    r = await client.delete(f"{url}/{tariff_id}", headers=if_match(admin, 1))
    assert r.status_code == 403, r.text

    # Another workspace: 404 on A's account, and none of A's items.
    theirs = other_ws.headers()
    assert (await client.get(url, headers=theirs)).status_code == 404
    r = await client.post(url, json=TARIFF, headers=theirs)
    assert r.status_code == 404, r.text
    other = await mar(client, theirs)
    assert other["items"] == []

    # A finance member limited to entity A: B's account is unknown; only A's items.
    member_a = await _limited(client, ws, a, Role.FINANCE)
    assert (await client.get(url, headers=member_a)).status_code == 200
    b_url = tariffs_url(made["b"]["account"])
    assert (await client.get(b_url, headers=member_a)).status_code == 404
    r = await client.post(b_url, json={**TARIFF, "effective_from": "2026-12-01"}, headers=member_a)
    assert r.status_code == 404, r.text
    mine = await mar(client, member_a)
    assert {i["subject"]["id"] for i in of_kind(mine, "refund_held")} == {made["a"]["claim"]}
    assert {i["subject"]["id"] for i in of_kind(mine, "bank_overcharge")} == {made["a"]["receipt"]}
