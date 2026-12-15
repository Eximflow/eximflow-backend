"""Export licence drawdowns by hand (#510, ADR 0455 §5): an approver gives a drawdown back with a
reason (the customs declaration is unchanged and the clearance hook never draws that line
again), and a trade user records one by hand. If-Match on the licence, status before version,
audit and `export_licence.*` events with `by_hand`, tenant and entity isolation.

The synthetic EAR regime and the order, licence and shipment helpers are `test_checks.py`'s. All
data is synthetic."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.constants import Role
from app.core.permissions import Permission, permissions_for
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.export_controls import ExportLicenceDrawdown
from app.repositories.event_hooks import HookScope
from app.services.export_controls import drawdowns
from tests.integration.conftest import Workspace
from tests.integration.customs.conftest import sb_date
from tests.integration.export_controls.test_checks import (
    DECLARATIONS,
    LICENCES,
    audits,
    clear_declaration,
    code,
    drawn_order,
    events,
    licence,
    ok,
    read_licence,
    regimes,
    shipped,
    sql,
    sys_ctx,
)
from tests.integration.masters.support import dubai_entity, member_headers
from tests.integration.platform_access.support import create_role, member_with_role

pytestmark = pytest.mark.asyncio

__all__ = ["regimes"]  # the fixture, used by name

SHUT_OUT = "Shut out: SB 1234567 cancelled by customs on 2026-12-04"


def at(headers: dict[str, str], version: int | None) -> dict[str, str]:
    h = dict(headers)
    if version is not None:
        h["If-Match"] = f'W/"{version}"'
    return h


def reverse_url(licence_id: str, drawdown_id: str) -> str:
    return f"{LICENCES}/{licence_id}/drawdowns/{drawdown_id}/reverse"


async def give_back(
    client: httpx.AsyncClient,
    ws: Workspace,
    licence_id: str,
    drawdown_id: str,
    version: int | None,
    *,
    reason: str = SHUT_OUT,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.post(
        reverse_url(licence_id, drawdown_id),
        json={"reason": reason},
        headers=at(headers or ws.headers(), version),
    )


async def record(
    client: httpx.AsyncClient,
    ws: Workspace,
    licence_id: str,
    body: dict[str, Any],
    version: int | None,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.post(
        f"{LICENCES}/{licence_id}/drawdowns",
        json=body,
        headers=at(headers or ws.headers(), version),
    )


async def cleared(
    client: httpx.AsyncClient, ws: Workspace
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
    """The example: licence (USD cap 500,000, used 120,000) drawn 20,000 by the clearance of
    shipment line 1: (licence read, shipment, declaration id, the clearance drawdown)."""
    customer, so, lic = await drawn_order(client, ws)
    shipment = await shipped(client, ws, so, customer)
    decl_id = await clear_declaration(client, ws, shipment["id"])
    after = await read_licence(client, ws, lic["id"])
    assert after["value_used"] == "140000.0000"
    [drawdown] = after["drawdowns"]
    assert drawdown["source"] == "clearance"
    return after, shipment, decl_id, drawdown


async def stored(ws: Workspace, licence_id: str) -> list[ExportLicenceDrawdown]:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        rows = await s.execute(
            select(ExportLicenceDrawdown).where(
                ExportLicenceDrawdown.licence_id == uuid.UUID(licence_id)
            )
        )
        return list(rows.scalars())


def of_type(found: list[DomainEvent], type_: str) -> list[DomainEvent]:
    return [e for e in found if e.type == type_]


async def trader_without_approvals(client: httpx.AsyncClient, ws: Workspace) -> dict[str, str]:
    role = await create_role(
        client,
        ws,
        {
            "name": f"Trade desk without approvals {uuid.uuid4().hex[:4]}",
            "permissions": ["tenant:read", "master:read", "trade:read", "trade:write"],
        },
    )
    assert "approvals:decide" not in role["permissions"]
    return await member_with_role(client, ws, role)


# ---------------------------------------------------------------- AC1 give back


async def test_an_approver_gives_back_a_clearance_drawdown_with_a_reason(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    lic, shipment, decl_id, dd = await cleared(client, ws)
    before = len(await audits(ws, lic["id"]))
    r = await give_back(client, ws, lic["id"], dd["id"], lic["version"])
    body = ok(r)
    assert r.headers["ETag"] == f'W/"{lic["version"] + 1}"'
    assert body["version"] == lic["version"] + 1
    assert (body["value_used"], body["value_balance"], body["status"]) == (
        "120000.0000",
        "380000.0000",
        "valid",
    )
    [back] = body["drawdowns"]
    assert back["id"] == dd["id"]
    assert back["reversed_at"] is not None
    assert back["reversed_by"] is not None
    assert back["reversal_reason"] == SHUT_OUT
    assert (back["note"], back["source"], back["value"]) == (None, "clearance", "20000.0000")
    # The customs declaration is left as it is.
    decl = ok(await client.get(f"{DECLARATIONS}/{decl_id}", headers=ws.headers()))
    assert decl["status"] != "cancelled"

    trail = await audits(ws, lic["id"])
    assert len(trail) == before + 1
    [entry] = [a for a in trail if SHUT_OUT in (a.summary or "")]
    assert entry.summary == (
        f"Drawdown of licence {lic['number']} for {shipment['ref']} given back: {SHUT_OUT}"
    )
    assert entry.changes == {"value_used": {"from": "140000.0000", "to": "120000.0000"}}
    [event] = of_type(await events(ws, lic["id"]), "export_licence.drawdown_reversed")
    assert event.payload == {
        "licence_id": lic["id"],
        "number": lic["number"],
        "regime": "EAR",
        "shipment_id": shipment["id"],
        "drawdown_ids": [dd["id"]],
        "value": "20000.0000",
        "currency": "USD",
        "quantity": None,
        "quantity_unit": None,
        "by_hand": True,
        "reason": SHUT_OUT,
    }


async def test_a_manual_drawdown_can_be_given_back_too(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    """A wrong by-hand row is corrected the same way. Amounts above what is used (data from
    before #116) leave the licence at 0, never negative."""
    customer, so, lic = await drawn_order(client, ws, used="0")
    shipment = await shipped(client, ws, so, customer)
    made = ok(
        await record(
            client,
            ws,
            lic["id"],
            {"shipment_id": shipment["id"], "value": "15000", "note": "Recorded by mistake"},
            lic["version"],
        ),
        201,
    )
    assert made["value_used"] == "15000.0000"
    [dd] = made["drawdowns"]
    assert dd["source"] == "manual"
    await sql(ws, "UPDATE export_licences SET value_used = 4000 WHERE id = :id", id=lic["id"])
    body = ok(await give_back(client, ws, lic["id"], dd["id"], made["version"]))
    assert body["value_used"] == "0.0000"
    assert body["drawdowns"][0]["reversal_reason"] == SHUT_OUT
    assert body["drawdowns"][0]["note"] == "Recorded by mistake"


# ---------------------------------------------------------------- AC2 refusals


async def test_give_back_needs_approvals_decide(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    lic, _, _, dd = await cleared(client, ws)
    trader = await trader_without_approvals(client, ws)
    r = await give_back(client, ws, lic["id"], dd["id"], lic["version"], headers=trader)
    assert (r.status_code, code(r)) == (403, "drawdown_reverse_forbidden")
    # Approvals without trade:write: refused by the route.
    finance = await ws.add_member(Role.FINANCE)
    r = await give_back(client, ws, lic["id"], dd["id"], lic["version"], headers=finance)
    assert r.status_code == 403
    viewer = await ws.add_member(Role.VIEWER)
    r = await give_back(client, ws, lic["id"], dd["id"], lic["version"], headers=viewer)
    assert r.status_code == 403
    unchanged = await read_licence(client, ws, lic["id"])
    assert (unchanged["value_used"], unchanged["version"]) == ("140000.0000", lic["version"])
    assert unchanged["drawdowns"][0]["reversed_at"] is None
    # The trade desk records by hand (it only lowers the balance).
    ok(
        await record(
            client,
            ws,
            lic["id"],
            {"shipment_id": dd["shipment_id"], "value": "100", "note": "Samples"},
            lic["version"],
            headers=trader,
        ),
        201,
    )


async def test_give_back_refusals_and_their_order(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    lic, _, _, dd = await cleared(client, ws)
    v = lic["version"]
    # Without approvals, even an unknown drawdown is 403 first.
    trader = await trader_without_approvals(client, ws)
    r = await give_back(client, ws, lic["id"], str(uuid.uuid4()), None, headers=trader)
    assert r.status_code == 428  # If-Match is read by the route, before the service
    r = await give_back(client, ws, lic["id"], str(uuid.uuid4()), v, headers=trader)
    assert (r.status_code, code(r)) == (403, "drawdown_reverse_forbidden")
    # Unknown licence; a drawdown of another licence.
    r = await give_back(client, ws, str(uuid.uuid4()), dd["id"], v)
    assert r.status_code == 404
    _, _, other = await drawn_order(client, ws)
    r = await give_back(client, ws, other["id"], dd["id"], other["version"])
    assert (r.status_code, code(r)) == (404, "drawdown_not_found")
    r = await give_back(client, ws, lic["id"], str(uuid.uuid4()), v)
    assert (r.status_code, code(r)) == (404, "drawdown_not_found")
    # No or stale If-Match; an empty reason.
    assert (await give_back(client, ws, lic["id"], dd["id"], None)).status_code == 428
    assert (await give_back(client, ws, lic["id"], dd["id"], v - 1)).status_code == 412
    assert (await give_back(client, ws, lic["id"], dd["id"], v, reason="  ")).status_code == 422
    r = await client.post(
        reverse_url(lic["id"], dd["id"]),
        json={"reason": "x", "extra": 1},
        headers=at(ws.headers(), v),
    )
    assert r.status_code == 422
    unchanged = await read_licence(client, ws, lic["id"])
    assert (unchanged["value_used"], unchanged["version"]) == ("140000.0000", v)
    assert unchanged["drawdowns"][0]["reversed_at"] is None

    # Given back once; again (with the old ETag too) is 409, not 412.
    ok(await give_back(client, ws, lic["id"], dd["id"], v))
    for version in (v, v + 1):
        r = await give_back(client, ws, lic["id"], dd["id"], version)
        assert (r.status_code, code(r)) == (409, "drawdown_already_reversed"), r.text
        assert r.json()["details"]["reversed_at"] is not None
    assert (await read_licence(client, ws, lic["id"]))["value_used"] == "120000.0000"

    # An archived licence: 409 before the version and the reversal checks.
    lic2, _, _, dd2 = await cleared(client, ws)
    await sql(ws, "UPDATE export_licences SET archived_at = now() WHERE id = :id", id=lic2["id"])
    for version in (lic2["version"], lic2["version"] - 1):
        r = await give_back(client, ws, lic2["id"], dd2["id"], version)
        assert (r.status_code, code(r)) == (409, "subject_archived")
    r = await record(
        client,
        ws,
        lic2["id"],
        {"shipment_id": dd2["shipment_id"], "value": "1", "note": "x"},
        lic2["version"] - 1,
    )
    assert (r.status_code, code(r)) == (409, "subject_archived")
    [row] = await stored(ws, lic2["id"])
    assert row.reversed_at is None


# ---------------------------------------------------------------- AC3 no re-draw


async def test_a_line_given_back_by_hand_is_not_drawn_again_by_the_hook(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    lic, _, decl_id, dd = await cleared(client, ws)
    ok(await give_back(client, ws, lic["id"], dd["id"], lic["version"]))
    # The goods are recorded leaving (a drawing event) on the same declaration...
    egm = {"kind": "egm", "date": (sb_date() + timedelta(days=1)).isoformat(), "ref": "EGM-5521"}
    ok(await client.post(f"{DECLARATIONS}/{decl_id}/events", json=egm, headers=ws.headers()), 201)
    # ...and the clearance (and exit) events are replayed through the hook.
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        recorded = list(
            (
                await s.execute(
                    select(DomainEvent).where(
                        DomainEvent.subject_id == uuid.UUID(decl_id),
                        DomainEvent.type == "customs_declaration.event_recorded",
                    )
                )
            ).scalars()
        )
        assert len(recorded) == 2
        for e in recorded:
            assert await drawdowns.build(HookScope(s), sys_ctx(ws)).on_event(e) == 0
    after = await read_licence(client, ws, lic["id"])
    assert after["value_used"] == "120000.0000"
    assert [d["id"] for d in after["drawdowns"]] == [dd["id"]]
    drawn = of_type(await events(ws, lic["id"]), "export_licence.drawn")
    assert len(drawn) == 1  # the first clearance only


# ---------------------------------------------------------------- AC4 record by hand


async def test_record_a_drawdown_by_hand(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    lic, shipment, _, dd = await cleared(client, ws)
    given = ok(await give_back(client, ws, lic["id"], dd["id"], lic["version"]))
    note = "15 of 20 pieces left on the second vessel"
    body = {
        "shipment_id": shipment["id"],
        "shipment_line_id": dd["shipment_line_id"],
        "value": "15000.00",
        "note": note,
    }
    r = await record(client, ws, lic["id"], body, given["version"])
    made = ok(r, 201)
    assert r.headers["ETag"] == f'W/"{given["version"] + 1}"'
    assert (made["value_used"], made["value_balance"], made["version"]) == (
        "135000.0000",
        "365000.0000",
        given["version"] + 1,
    )
    new = next(d for d in made["drawdowns"] if d["id"] != dd["id"])
    assert (new["source"], new["currency"], new["value"], new["quantity"], new["note"]) == (
        "manual",
        "USD",
        "15000.0000",
        None,
        note,
    )
    assert (new["shipment_line_id"], new["reversed_at"], new["created_by"]) == (
        dd["shipment_line_id"],
        None,
        new["created_by"],
    )
    assert new["created_by"] is not None
    assert any(
        a.summary
        == f"Drawdown of licence {lic['number']} for {shipment['ref']} recorded by hand: {note}"
        and a.changes == {"value_used": {"from": "120000.0000", "to": "135000.0000"}}
        for a in await audits(ws, lic["id"])
    )
    by_hand = [
        e
        for e in of_type(await events(ws, lic["id"]), "export_licence.drawn")
        if e.payload.get("by_hand")
    ]
    assert [e.payload for e in by_hand] == [
        {
            "licence_id": lic["id"],
            "number": lic["number"],
            "regime": "EAR",
            "shipment_id": shipment["id"],
            "drawdown_ids": [new["id"]],
            "value": "15000.0000",
            "currency": "USD",
            "quantity": None,
            "quantity_unit": None,
            "by_hand": True,
            "note": note,
        }
    ]
    # Above the balance: stored, and the licence shows exhausted.
    over = ok(
        await record(
            client,
            ws,
            lic["id"],
            {"shipment_id": shipment["id"], "value": "400000", "note": "Late correction"},
            made["version"],
        ),
        201,
    )
    assert (over["value_used"], over["value_balance"], over["status"]) == (
        "535000.0000",
        "-35000.0000",
        "exhausted",
    )


async def test_record_a_quantity_by_hand(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    customer, so, _ = await drawn_order(client, ws)
    shipment = await shipped(client, ws, so, customer)
    lic = await licence(
        client,
        ws,
        customer,
        used="0",
        currency=None,
        value_cap=None,
        quantity_cap="100",
        quantity_unit="C62",
    )
    made = ok(
        await record(
            client,
            ws,
            lic["id"],
            {"shipment_id": shipment["id"], "quantity": "7", "note": "Spares"},
            lic["version"],
        ),
        201,
    )
    assert (made["quantity_used"], made["quantity_balance"]) == ("7.0000", "93.0000")
    [dd] = made["drawdowns"]
    assert (dd["value"], dd["currency"], dd["quantity"]) == (None, None, "7.0000")
    [event] = of_type(await events(ws, lic["id"]), "export_licence.drawn")
    assert (event.payload["quantity"], event.payload["quantity_unit"]) == ("7.0000", "C62")


async def test_record_by_hand_replays_with_the_idempotency_key(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    customer, so, lic = await drawn_order(client, ws)
    shipment = await shipped(client, ws, so, customer)
    headers = {**ws.headers(), "Idempotency-Key": f"dd-{uuid.uuid4()}"}
    body = {"shipment_id": shipment["id"], "value": "500", "note": "Samples sent by courier"}
    first = await record(client, ws, lic["id"], body, lic["version"], headers=headers)
    again = await record(client, ws, lic["id"], body, lic["version"], headers=headers)
    assert (first.status_code, again.status_code) == (201, 201)
    assert again.json() == first.json()
    assert again.headers["ETag"] == first.headers["ETag"]
    assert len(await stored(ws, lic["id"])) == 1
    assert (await read_licence(client, ws, lic["id"]))["value_used"] == "120500.0000"
    assert len(of_type(await events(ws, lic["id"]), "export_licence.drawn")) == 1


# ---------------------------------------------------------------- AC5 validation


async def test_record_by_hand_validation(
    client: httpx.AsyncClient, ws: Workspace, regimes: None
) -> None:
    customer, so, lic = await drawn_order(client, ws)
    shipment = await shipped(client, ws, so, customer)
    v = lic["version"]
    sid = shipment["id"]

    async def refused(lic_id: str, body: dict[str, Any], version: int = v) -> str | None:
        r = await record(client, ws, lic_id, {"note": "x", **body}, version)
        assert r.status_code == 422, r.text
        return code(r)

    assert await refused(lic["id"], {"shipment_id": sid}) == "drawdown_amount_required"
    assert await refused(lic["id"], {"shipment_id": sid, "quantity": "2"}) == (
        "drawdown_quantity_not_tracked"
    )
    qty_only = await licence(
        client,
        ws,
        customer,
        used="0",
        currency=None,
        value_cap=None,
        quantity_cap="100",
        quantity_unit="C62",
    )
    assert await refused(qty_only["id"], {"shipment_id": sid, "value": "10"}, 1) == (
        "drawdown_value_not_tracked"
    )
    jpy = await licence(client, ws, customer, used="0", currency="JPY", value_cap="1000000")
    assert await refused(jpy["id"], {"shipment_id": sid, "value": "100.50"}, 1) == (
        "amount_precision"
    )
    assert await refused(lic["id"], {"shipment_id": str(uuid.uuid4()), "value": "1"}) == (
        "drawdown_shipment_invalid"
    )
    # The line of another shipment, or none at all.
    # The first shipment already allocated the entire order line.
    other_customer, other_so, _ = await drawn_order(client, ws)
    other = await shipped(client, ws, other_so, other_customer)
    other_lines = ok(
        await client.get(f"/api/v1/shipments/{other['id']}/lines", headers=ws.headers())
    )
    line_ids = [ln["id"] for ln in other_lines]
    assert line_ids
    for line_id in (line_ids[0], str(uuid.uuid4())):
        body = {"shipment_id": sid, "shipment_line_id": line_id, "value": "1"}
        assert await refused(lic["id"], body) == "drawdown_line_invalid"
    # Another entity's licence for this shipment.
    dxb = await dubai_entity(client, ws)
    elsewhere = await licence(client, ws, customer, used="0", entity_id=dxb["id"])
    assert await refused(elsewhere["id"], {"shipment_id": sid, "value": "1"}, 1) == (
        "drawdown_shipment_invalid"
    )
    # An import shipment.
    await sql(ws, "UPDATE shipments SET trade_direction = 'import' WHERE id = :id", id=other["id"])
    assert await refused(lic["id"], {"shipment_id": other["id"], "value": "1"}) == (
        "drawdown_shipment_invalid"
    )
    # Floats and unknown fields: the schema's 422.
    for body in (
        {"shipment_id": sid, "value": 10.5},
        {"shipment_id": sid, "value": "1", "currency": "USD"},
        {"shipment_id": sid, "value": "1", "note": ""},
    ):
        r = await record(client, ws, lic["id"], {"note": "x", **body}, v)
        assert r.status_code == 422, r.text
    assert (
        await record(client, ws, lic["id"], {"shipment_id": sid, "value": "1", "note": "x"}, None)
    ).status_code == 428
    r = await record(client, ws, lic["id"], {"shipment_id": sid, "value": "1", "note": "x"}, v + 1)
    assert r.status_code == 412
    unchanged = await read_licence(client, ws, lic["id"])
    assert (unchanged["value_used"], unchanged["version"], unchanged["drawdowns"]) == (
        "120000.0000",
        v,
        [],
    )


# ---------------------------------------------------------------- AC6 isolation


async def test_drawdowns_by_hand_are_tenant_and_entity_isolated(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, regimes: None
) -> None:
    lic, shipment, _, dd = await cleared(client, ws)
    v = lic["version"]
    body = {"shipment_id": shipment["id"], "value": "1", "note": "x"}
    # Another workspace: the licence and the drawdown don't exist.
    theirs = other_ws.headers()
    assert (await give_back(client, ws, lic["id"], dd["id"], v, headers=theirs)).status_code == 404
    assert (await record(client, ws, lic["id"], body, v, headers=theirs)).status_code == 404
    # A member limited to another entity.
    dxb = await dubai_entity(client, ws)
    ops, member_id = await member_headers(client, ws, Role.OPERATIONS)
    ok(
        await client.put(
            f"/api/v1/workspace/members/{member_id}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=ws.headers(),
        )
    )
    assert {Permission.TRADE_WRITE, Permission.APPROVALS_DECIDE} <= permissions_for(Role.OPERATIONS)
    assert (await give_back(client, ws, lic["id"], dd["id"], v, headers=ops)).status_code == 404
    assert (await record(client, ws, lic["id"], body, v, headers=ops)).status_code == 404
    unchanged = await read_licence(client, ws, lic["id"])
    assert (unchanged["value_used"], unchanged["version"]) == ("140000.0000", v)
    assert [d["reversed_at"] for d in unchanged["drawdowns"]] == [None]
