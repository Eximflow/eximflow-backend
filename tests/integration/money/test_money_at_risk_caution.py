"""#998 money at risk over HTTP: the `proceeds_caution_risk` kind from #885's alert (IN pack,
FEMA 23(R)/2026-RB Reg 13: further exports restricted 12 months after the due date). The line, its
action and link, the grand total that counts the same money once (`in_grand_total`), the snapshot
row and its total, permissions and isolation between workspaces. Synthetic data; today is
2026-12-11 (frozen); IN invoices issued before 2025-11-14 fall due nine months later."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.services.money_at_risk import MoneyAtRiskSnapshot
from tests.integration.alerts.test_alerts_api import _rows
from tests.integration.conftest import Workspace
from tests.integration.money.support import fx_rate
from tests.integration.payments.support import API, ok
from tests.integration.payments.test_export_proceeds_api import _bill, _deadline, _paid

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
TODAY = NOW.date()
MAR = f"{API}/money-at-risk"
KIND = "proceeds_caution_risk"
RULE = "Further exports only against full advance payment or an irrevocable letter of credit"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def amounts(figure: dict[str, Any]) -> list[tuple[str, str | None, int]]:
    return [(a["currency"], a["amount"], a["count"]) for a in figure["amounts"]]


async def get(client: httpx.AsyncClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    body: dict[str, Any] = ok(await client.get(MAR, params=params, headers=headers))
    return body


async def _ten_days(client: httpx.AsyncClient, ws: Workspace) -> dict[str, Any]:
    """USD 12,000 unpaid, due 2025-12-21: the restriction applies from 2026-12-21 (10 days)."""
    return await _bill(client, ws, amount="12000.00", issued="2025-03-21")


async def _past(client: httpx.AsyncClient, ws: Workspace) -> dict[str, Any]:
    """USD 1,000 with 100 received, due 2025-11-30: the restriction applied from 2026-11-30."""
    made = await _bill(client, ws, amount="1000.00", paid="100.00", issued="2025-02-28")
    for record_id in made["records"]:
        await _deadline(ws, record_id, "2025-11-30")
    return made


def _caution(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [i for i in body["items"] if i["kind"] == KIND]


def _kinds(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {k["kind"]: k for k in body["kinds"]}


# ---------------------------------------------------------------- AC1, AC3


async def test_ac1_ac3_line_and_grand_total_once(client: httpx.AsyncClient, ws: Workspace) -> None:
    made = await _ten_days(client, ws)
    await fx_rate(client, ws, "USD", "INR", "84", "2026-12-09")
    sb = made["sb"]
    body = await get(client, ws.headers())

    (line,) = _caution(body)
    # --- #1058 one line per currency: the key carries it
    assert line["key"] == f"{KIND}:customs_declaration:{sb['id']}:USD"
    assert (line["currency"], line["amount"], line["base_amount"]) == (
        "USD",
        "12000.0000",
        "1008000.0000",
    )
    assert line["suggested_action"] == {
        "code": "chase_buyer_before_limit",
        "label": "Chase the buyer before the limit",
    }
    assert (line["due_on"], line["days_left"]) == ("2026-12-21", 10)
    assert line["subject"] == {
        "type": "customs_declaration",
        "id": sb["id"],
        "ref": sb["number"],
        "href": f"/payments/realisation/countdown?declaration_id={sb['id']}",
    }
    assert line["explanation"].startswith("USD 12,000.00 from ")
    assert (
        f"from 21 Dec 2026 (10 days left) the regulator's limit applies: {RULE}."
        in (line["explanation"])
    )

    # AC3: the same money is listed under `proceeds_deadline` too; the grand total counts it once.
    deadline = [i for i in body["items"] if i["kind"] == "proceeds_deadline"]
    assert [(i["currency"], i["amount"]) for i in deadline] == [("USD", "12000.0000")]
    assert len(body["items"]) == 2
    assert amounts(body["total"]) == [("USD", "12000.0000", 1)]
    assert Decimal(body["total"]["base"]) == Decimal("1008000")
    kinds = _kinds(body)
    assert KIND in kinds
    assert kinds[KIND]["in_grand_total"] is False
    assert (kinds[KIND]["count"], amounts(kinds[KIND]["total"])) == (
        1,
        [("USD", "12000.0000", 1)],
    )
    assert kinds[KIND]["label"] == "Proceeds near the regulator's limit"
    assert all(k["in_grand_total"] is True for name, k in kinds.items() if name != KIND)
    assert amounts(kinds["proceeds_deadline"]["total"]) == [("USD", "12000.0000", 1)]

    # Only this kind: listed with its total; the grand total still leaves it out.
    only = await get(client, ws.headers(), kind=[KIND])
    assert [i["kind"] for i in only["items"]] == [KIND]
    assert only["total"]["amounts"] == []
    assert _kinds(only)[KIND]["count"] == 1


# ---------------------------------------------------------------- AC2


async def test_ac2_past_the_limit(client: httpx.AsyncClient, ws: Workspace) -> None:
    made = await _past(client, ws)
    body = await get(client, ws.headers())
    (line,) = _caution(body)
    assert line["subject"]["id"] == made["sb"]["id"]
    assert (line["currency"], line["amount"]) == ("USD", "900.0000")
    assert (line["due_on"], line["days_left"]) == ("2026-11-30", -11)
    assert line["suggested_action"]["code"] == "chase_buyer_before_limit"
    # passed: the "limit applies since" sentence.
    assert f"regulator's limit applies since 30 Nov 2026: {RULE}." in line["explanation"]
    # The critical severity is carried through to the alerts feed of the same record.
    feed = ok(
        await client.get(
            f"{API}/alerts",
            params={"kind": [KIND], "include_snoozed": "true"},
            headers=ws.headers(),
        )
    )
    (alert,) = feed["items"]
    # --- #1058 the line's key is the alert's plus the line's currency
    assert line["key"] == f"{alert['key']}:USD"
    assert alert["severity"] == "critical"


# ---------------------------------------------------------------- AC5


@pytest.mark.parametrize("role", [Role.OPERATIONS, Role.VIEWER, Role.SALES])
async def test_ac5_permissions_and_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, role: Role
) -> None:
    await _ten_days(client, ws)
    # Without finance:read: neither the kind nor its total.
    headers = await ws.add_member(role)
    assert (await client.get(MAR, headers=headers)).status_code == 403
    # Finance sees it.
    finance = await ws.add_member(Role.FINANCE)
    assert len(_caution(await get(client, finance))) == 1
    # Another workspace never sees this one's bill.
    theirs = await get(client, other_ws.headers())
    assert _caution(theirs) == []
    assert _kinds(theirs)[KIND]["count"] == 0
    assert _kinds(theirs)[KIND]["total"]["amounts"] == []


# ---------------------------------------------------------------- AC6


async def test_ac6_snapshot_stores_the_kind_and_excludes_it(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    made = await _ten_days(client, ws)
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    report = await MoneyAtRiskSnapshot(ws.sessions).snapshot_tenant(ctx, now=NOW)
    assert report.items == 2
    key = f"{KIND}:customs_declaration:{made['sb']['id']}:USD"  # --- #1058
    rows = await _rows(
        ws,
        "SELECT item_key, kind, subject_type, currency, last_amount, resolution"
        " FROM money_at_risk_items ORDER BY kind",
    )
    by_kind = {r[1]: r for r in rows}
    assert set(by_kind) == {KIND, "proceeds_deadline"}
    assert tuple(by_kind[KIND]) == (
        key,
        KIND,
        "customs_declaration",
        "USD",
        Decimal("12000.0000"),
        None,
    )
    # The money comes in: the caution row resolves (never lost); the recovery counts once, under
    # `proceeds_deadline`.
    await _paid(client, ws, made["invoice"], "12000.00")
    await MoneyAtRiskSnapshot(ws.sessions).snapshot_tenant(ctx, now=NOW)
    rows = await _rows(
        ws,
        "SELECT item_key, kind, resolution, recovered_amount FROM money_at_risk_items",
    )
    resolved = {r[0]: (r[1], r[2], r[3]) for r in rows}
    assert resolved[key] == (KIND, "cleared", None)
    invoice_key = f"proceeds_deadline:invoice:{made['invoice']['id']}"
    assert resolved[invoice_key] == ("proceeds_deadline", "recovered", Decimal("12000.0000"))
    body = await get(client, ws.headers())
    assert _caution(body) == []
    assert amounts(body["recovered"]) == [("USD", "12000.0000", 1)]
