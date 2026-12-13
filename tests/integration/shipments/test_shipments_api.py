"""The shipment resource: create, read, update, list with filters, grouping and pagination,
idempotency, If-Match, validation, permissions and tenant isolation."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core.constants import Role
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.shipments.conftest import (
    T0,
    TASKS,
    URL,
    add_booking,
    add_line,
    iso,
    make_party,
    make_shipment,
    shipment_body,
    task_body,
    transition,
)
from tests.integration.shipments.helpers import system_ctx

# ---------------------------------------------------------------- create / read


async def test_create_returns_201_with_ref_etag_and_defaults(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await make_party(client, ws)
    r = await client.post(URL, json=shipment_body(customer), headers=ws.headers())
    assert r.status_code == 201, r.text
    body = r.json()
    assert r.headers["etag"] == 'W/"1"'
    assert body["ref"] == "EXP-0001"
    assert body["trade_direction"] == "export"
    assert body["status"] == "open"
    assert body["phase"] == "planning"
    assert body["stage"] == "planning"  # deprecated alias, one release
    assert {k: v["state"] for k, v in body["tracks"].items()} == {
        "ops": "planning",
        "documents": "not_started",
        "money": "not_invoiced",
        "regulatory": "not_started",
    }
    assert body["tracks"]["ops"]["label"] == "Planning"
    assert body["tracks"]["ops"]["since"] is not None
    assert body["mode"] == "sea"
    assert body["is_fcl"] is True
    assert body["risk_level"] == "on_track"
    assert body["risk_reasons"] == []
    assert body["risk_computed_at"] is not None
    assert body["customer_id"] == customer
    assert body["value_amount"] is None

    second = await client.post(URL, json=shipment_body(customer), headers=ws.headers())
    assert second.json()["ref"] == "EXP-0002"


async def test_import_shipments_use_their_own_series(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws, trade_direction="import", destination_country="IN")
    assert s["ref"] == "IMP-0001"
    assert s["trade_direction"] == "import"


async def test_create_normalises_codes(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await make_shipment(client, ws, pol="innsa", pod=" deham ", destination_country="de")
    assert (s["pol"], s["pod"], s["destination_country"]) == ("INNSA", "DEHAM", "DE")


@pytest.mark.parametrize(
    ("overrides", "loc"),
    [
        ({"incoterm": "FOO"}, "incoterm"),
        ({"payment_method": "cheque"}, "payment_method"),
        ({"pol": "INNS1"}, "pol"),  # 0 and 1 are not UN/LOCODE characters
        ({"pod": "DEHAM1"}, "pod"),
        ({"destination_country": "Germany"}, "destination_country"),
        ({"mode": "teleport"}, "mode"),
        ({"trade_direction": "both"}, "trade_direction"),
        ({"etd": "2026-12-10T00:00:00"}, "etd"),  # naive datetimes are refused
        ({"stage": "closed"}, "stage"),  # tracks only change through transitions
        ({"ops_state": "sailed"}, "ops_state"),
        ({"phase": "closed"}, "phase"),
        ({"ref": "EXP-9999"}, "ref"),
        ({"payment_terms_days": -1}, "payment_terms_days"),
        ({"customer_id": None}, "customer_id"),
    ],
)
async def test_create_validation_is_422(
    client: httpx.AsyncClient, ws: Workspace, overrides: dict[str, Any], loc: str
) -> None:
    customer = await make_party(client, ws)
    r = await client.post(URL, json=shipment_body(customer, **overrides), headers=ws.headers())
    assert r.status_code == 422, r.text
    assert any(loc in e["loc"] for e in r.json()["errors"])


async def test_eta_before_etd_is_422(client: httpx.AsyncClient, ws: Workspace) -> None:
    customer = await make_party(client, ws)
    body = shipment_body(customer, etd=iso(T0 + timedelta(days=5)), eta=iso(T0))
    r = await client.post(URL, json=body, headers=ws.headers())
    assert r.status_code == 422


async def test_unknown_or_foreign_party_is_400(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    foreign = await make_party(client, other_ws)
    r = await client.post(URL, json=shipment_body(foreign), headers=ws.headers())
    assert r.status_code == 400
    assert r.json()["details"] == {"party_id": foreign}
    mine = await make_party(client, ws)
    r = await client.post(
        URL, json=shipment_body(mine, notify_party_id=foreign), headers=ws.headers()
    )
    assert r.status_code == 400


async def test_owner_must_be_a_member(client: httpx.AsyncClient, ws: Workspace) -> None:
    customer = await make_party(client, ws)
    r = await client.post(
        URL, json=shipment_body(customer, owner_user_id=str(ws.owner_id)), headers=ws.headers()
    )
    assert r.status_code == 201
    assert r.json()["owner_user_id"] == str(ws.owner_id)
    r = await client.post(
        URL,
        json=shipment_body(customer, owner_user_id="01936f1e-0000-7000-8000-00000000abcd"),
        headers=ws.headers(),
    )
    assert r.status_code == 400


async def test_idempotent_create_replays_and_conflicts(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await make_party(client, ws)
    headers = {**ws.headers(), "Idempotency-Key": "ship-create-1"}
    first = await client.post(URL, json=shipment_body(customer), headers=headers)
    again = await client.post(URL, json=shipment_body(customer), headers=headers)
    assert first.status_code == again.status_code == 201
    assert first.json()["id"] == again.json()["id"]
    assert first.json()["ref"] == again.json()["ref"]
    listed = (await client.get(URL, headers=ws.headers())).json()["items"]
    assert len(listed) == 1
    other = await client.post(URL, json=shipment_body(customer, incoterm="FOB"), headers=headers)
    assert other.status_code == 409


async def test_get_detail_has_everything_for_the_shipment_file(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    await add_line(client, ws, s["id"])
    await add_booking(client, ws, s["id"])
    r = await client.get(f"{URL}/{s['id']}", headers=ws.headers())
    assert r.status_code == 200
    d = r.json()
    assert r.headers["etag"] == f'W/"{d["version"]}"'
    assert d["customer_name"] == "Synthetic Buyer GmbH"
    assert d["phase_label"] == "Planning"
    allowed = {(o["track"], o["to"]) for o in d["transitions"] if o["allowed"]}
    assert ("ops", "booked") not in allowed  # the booking is only requested
    assert {("shipment", "on_hold"), ("shipment", "cancelled")} <= allowed
    assert ("ops", "cargo_ready") in allowed
    assert len(d["lines"]) == 1
    assert d["current_booking"]["vessel_name"] == "SYNTHETIC STAR"
    assert [c["kind"] for c in d["cutoffs"]] == ["si", "vgm", "cy"]
    assert d["cutoffs"][0]["label"] == "SI cut-off"
    assert d["containers"] == []
    assert d["milestones"] == []
    assert d["open_tasks"] == []
    assert d["etd"] == d["current_booking"]["etd"]


async def test_get_unknown_and_foreign_shipment_is_404(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    s = await make_shipment(client, other_ws)
    assert (await client.get(f"{URL}/{s['id']}", headers=ws.headers())).status_code == 404
    r = await client.get(f"{URL}/01936f1e-0000-7000-8000-000000000000", headers=ws.headers())
    assert r.status_code == 404
    assert r.json()["detail"] == "Shipment not found."
    hold = await transition(client, ws, s["id"], "shipment", "on_hold", reason="x")
    assert hold.status_code == 404


# ---------------------------------------------------------------- update


async def test_patch_needs_if_match(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await make_shipment(client, ws)
    url = f"{URL}/{s['id']}"
    r = await client.patch(url, json={"incoterm": "FOB"}, headers=ws.headers())
    assert r.status_code == 428
    r = await client.patch(
        url, json={"incoterm": "FOB"}, headers={**ws.headers(), "If-Match": "nonsense"}
    )
    assert r.status_code == 412
    r = await client.patch(
        url, json={"incoterm": "FOB"}, headers={**ws.headers(), "If-Match": 'W/"9"'}
    )
    assert r.status_code == 412
    assert r.json()["details"] == {"current_version": 1}


async def test_patch_updates_bumps_version_and_records_changes(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    url = f"{URL}/{s['id']}"
    r = await client.patch(
        url,
        json={"incoterm": "FOB", "incoterm_place": "Nhava Sheva", "notes": "Synthetic note"},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    assert r.status_code == 200, r.text
    assert r.headers["etag"] == 'W/"2"'
    assert r.json()["incoterm"] == "FOB"
    audit = await client.get(
        "/api/v1/audit",
        params={"subject_type": "shipment", "subject_id": s["id"]},
        headers=ws.headers(),
    )
    latest = audit.json()["items"][0]
    assert latest["changes"]["incoterm"] == {"from": "CIF", "to": "FOB"}

    # The same values again change nothing and don't bump the version.
    r = await client.patch(
        url, json={"incoterm": "FOB"}, headers={**ws.headers(), "If-Match": 'W/"2"'}
    )
    assert r.status_code == 200
    assert r.json()["version"] == 2


@pytest.mark.parametrize(
    "body",
    [
        {"customer_id": None},
        {"incoterm": None},
        {"destination_country": None},
        {"payment_method": None},
        {"trade_direction": "import"},
        {"stage": "docs"},
        {"phase": "closed"},
        {"money_state": "paid"},
        {"risk_level": "blocking"},
    ],
)
async def test_patch_rejects_clearing_required_or_derived_fields(
    client: httpx.AsyncClient, ws: Workspace, body: dict[str, Any]
) -> None:
    s = await make_shipment(client, ws)
    r = await client.patch(
        f"{URL}/{s['id']}", json=body, headers={**ws.headers(), "If-Match": 'W/"1"'}
    )
    assert r.status_code == 422


async def test_patch_eta_before_existing_etd_is_400(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws, etd=iso(T0 + timedelta(days=20)))
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"eta": iso(T0 + timedelta(days=2))},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    assert r.status_code == 400


# ---------------------------------------------------------------- permissions


async def test_viewer_reads_but_cannot_write(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await make_shipment(client, ws)
    sid = s["id"]
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(URL, headers=viewer)).status_code == 200
    assert (await client.get(f"{URL}/{sid}", headers=viewer)).status_code == 200
    for path in (
        "/timeline?from=2026-12-01T00:00:00Z&to=2026-12-31T00:00:00Z",
        "/calendar",
        "/map",
    ):
        assert (await client.get(URL + path, headers=viewer)).status_code == 200
    writes: list[tuple[str, str, dict[str, Any]]] = [
        ("POST", URL, shipment_body(s["customer_id"])),
        ("PATCH", f"{URL}/{sid}", {"notes": "x"}),
        ("POST", f"{URL}/{sid}/transitions", {"track": "shipment", "to": "on_hold", "reason": "x"}),
        (
            "POST",
            f"{URL}/{sid}/lines",
            {"description": "x", "quantity": "1", "quantity_unit": "KGM"},
        ),
        ("POST", f"{URL}/{sid}/bookings", {"carrier_id": s["customer_id"]}),
        ("POST", f"{URL}/{sid}/containers", {}),
        ("POST", f"{URL}/{sid}/milestones", {"code": "CARGO_READY", "planned_at": iso(T0)}),
        ("POST", TASKS, task_body(sid, title="x")),
    ]
    for method, url, body in writes:
        r = await client.request(method, url, json=body, headers={**viewer, "If-Match": 'W/"1"'})
        assert r.status_code == 403, (method, url, r.text)
    # Finance can read shipments but not change them.
    finance = await ws.add_member(Role.FINANCE)
    assert (await client.get(URL, headers=finance)).status_code == 200
    r = await client.post(TASKS, json=task_body(sid, title="x"), headers=finance)
    assert r.status_code == 403
    # Ops can.
    ops = await ws.add_member(Role.OPS)
    r = await client.post(TASKS, json=task_body(sid, title="Call the CHA"), headers=ops)
    assert r.status_code == 201


async def test_no_token_is_401(client: httpx.AsyncClient) -> None:
    assert (await client.get(URL)).status_code == 401


# ---------------------------------------------------------------- list, filters, pagination


async def refs(client: httpx.AsyncClient, ws: Workspace, **params: Any) -> set[str]:
    r = await client.get(URL, params=params, headers=ws.headers())
    assert r.status_code == 200, r.text
    return {row["ref"] for row in r.json()["items"]}


async def test_list_rows_carry_names_booking_and_value(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    await add_line(client, ws, s["id"])
    await add_booking(client, ws, s["id"], booking_number="BKG-ROW-1")
    row = (await client.get(URL, headers=ws.headers())).json()["items"][0]
    assert row["customer_name"] == "Synthetic Buyer GmbH"
    assert row["vessel_name"] == "SYNTHETIC STAR"
    assert row["booking_number"] == "BKG-ROW-1"
    assert row["value_amount"] == "45000.5000"
    assert row["value_currency"] == "USD"
    assert (await client.get(URL, headers=ws.headers())).json()["groups"] is None
    # #1031: the row carries the same origin_country as the detail read.
    assert row["origin_country"] == "IN"
    detail = (await client.get(f"{URL}/{s['id']}", headers=ws.headers())).json()
    assert row["origin_country"] == detail["origin_country"]


async def test_list_filters(client: httpx.AsyncClient, ws: Workspace) -> None:
    acme = await make_party(client, ws, name="Acme Synthetic Imports")
    zen = await make_party(client, ws, name="Zen Synthetic Trading")
    a = await make_shipment(client, ws, acme)
    b = await make_shipment(client, ws, zen, trade_direction="import", destination_country="IN")
    c = await make_shipment(client, ws, zen)
    await add_line(client, ws, c["id"])
    await add_booking(
        client, ws, c["id"], vessel_name="MAERSK SYNTH", booking_number="BK777", status="confirmed"
    )
    await transition(client, ws, b["id"], "documents", "in_progress")
    await transition(client, ws, a["id"], "regulatory", "not_applicable", reason="Samples")
    r = await client.post(
        "/api/v1/products",
        json={"sku": "SPICE-1", "name": "Cumin seed", "category": "agri", "unit": "KGM"},
        headers=ws.headers(),
    )
    await add_line(client, ws, a["id"], product_id=r.json()["id"])
    await client.post(
        f"{URL}/{b['id']}/containers",
        json={"container_number": "CSQU3054383"},
        headers=ws.headers(),
    )

    assert await refs(client, ws) == {a["ref"], b["ref"], c["ref"]}
    assert await refs(client, ws, phase="pre_shipment") == {c["ref"]}
    assert await refs(client, ws, phase=["pre_shipment", "planning"]) == {
        a["ref"],
        b["ref"],
        c["ref"],
    }
    assert await refs(client, ws, ops="booked") == {c["ref"]}
    assert await refs(client, ws, documents="in_progress") == {b["ref"]}
    assert await refs(client, ws, documents=["in_progress", "not_started"]) == {
        a["ref"],
        b["ref"],
        c["ref"],
    }
    assert await refs(client, ws, regulatory="not_applicable") == {a["ref"]}
    assert await refs(client, ws, money="paid") == set()
    assert await refs(client, ws, phase="pre_shipment", customer=acme) == set()
    assert await refs(client, ws, customer=zen) == {b["ref"], c["ref"]}
    assert await refs(client, ws, trade_direction="import") == {b["ref"]}
    assert await refs(client, ws, cargo="agri") == {a["ref"]}
    assert await refs(client, ws, cargo="chemicals") == set()
    assert await refs(client, ws, risk="on_track") == {a["ref"], b["ref"], c["ref"]}
    assert await refs(client, ws, risk="blocking") == set()
    assert await refs(client, ws, q=a["ref"].lower()) == {a["ref"]}
    assert await refs(client, ws, q="acme") == {a["ref"]}
    assert await refs(client, ws, q="maersk") == {c["ref"]}
    for port in ("innsa", "DEHAM", "Hamburg"):
        assert await refs(client, ws, q=port) == {a["ref"], b["ref"], c["ref"]}
    assert await refs(client, ws, q="not-a-port") == set()
    assert await refs(client, ws, q="BK777") == {c["ref"]}
    assert await refs(client, ws, q="3054383") == {b["ref"]}
    assert await refs(client, ws, q="%") == set()  # LIKE wildcards are literal
    assert (
        await client.get(URL, params={"phase": "nope"}, headers=ws.headers())
    ).status_code == 422
    assert (
        await client.get(URL, params={"ops": "at_sea"}, headers=ws.headers())
    ).status_code == 422
    assert (
        await client.get(URL, params={"cargo": "nope"}, headers=ws.headers())
    ).status_code == 422


async def test_cursor_pagination_walks_newest_first(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await make_party(client, ws)
    made = [(await make_shipment(client, ws, customer))["ref"] for _ in range(5)]
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = (await client.get(URL, params=params, headers=ws.headers())).json()
        seen.extend(row["ref"] for row in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == list(reversed(made))
    r = await client.get(URL, params={"cursor": "garbage"}, headers=ws.headers())
    assert r.status_code == 400


async def test_group_by_phase_counts_sums_and_rows(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await make_party(client, ws)
    a = await make_shipment(client, ws, customer)
    b = await make_shipment(client, ws, customer)
    c = await make_shipment(client, ws, customer)
    await add_line(client, ws, a["id"], value_amount="100.25", value_currency="USD")
    await add_line(client, ws, b["id"], value_amount="200.50", value_currency="USD")
    await add_line(client, ws, c["id"], value_amount="1000", value_currency="EUR")
    await add_booking(client, ws, c["id"], status="confirmed")

    body = (await client.get(URL, params={"group_by": "phase"}, headers=ws.headers())).json()
    assert body["group_by"] == "phase"
    groups = {g["key"]: g for g in body["groups"]}
    assert list(groups) == ["planning", "pre_shipment"]
    assert groups["planning"]["label"] == "Planning"
    assert groups["planning"]["count"] == 2
    assert groups["planning"]["totals"] == [{"currency": "USD", "amount": "300.7500"}]
    assert {r["ref"] for r in groups["planning"]["items"]} == {a["ref"], b["ref"]}
    assert groups["pre_shipment"]["totals"] == [{"currency": "EUR", "amount": "1000.0000"}]
    assert len(body["items"]) == 3

    with_empty = (
        await client.get(
            URL, params={"group_by": "phase", "show_empty": "true"}, headers=ws.headers()
        )
    ).json()
    keys = [g["key"] for g in with_empty["groups"]]
    assert keys == [
        "planning",
        "pre_shipment",
        "in_transit",
        "post_shipment",
        "ready_to_close",
        "on_hold",
        "closed",
        "cancelled",
    ]
    empty = next(g for g in with_empty["groups"] if g["key"] == "in_transit")
    assert empty == {
        "key": "in_transit",
        "label": "In transit",
        "count": 0,
        "totals": [],
        "items": [],
    }


@pytest.mark.parametrize(
    ("group_by", "keys", "row_key"),
    [
        ("ops", ["planning", "booked"], "ops"),
        ("documents", ["not_started"], "documents"),
        ("money", ["not_invoiced"], "money"),
        ("regulatory", ["not_started"], "regulatory"),
    ],
)
async def test_group_by_each_track(
    client: httpx.AsyncClient, ws: Workspace, group_by: str, keys: list[str], row_key: str
) -> None:
    customer = await make_party(client, ws)
    a = await make_shipment(client, ws, customer)
    b = await make_shipment(client, ws, customer)
    await add_line(client, ws, b["id"])
    await add_booking(client, ws, b["id"], status="confirmed")
    body = (await client.get(URL, params={"group_by": group_by}, headers=ws.headers())).json()
    assert [g["key"] for g in body["groups"]] == keys
    for g in body["groups"]:
        assert all(r["tracks"][row_key]["state"] == g["key"] for r in g["items"])
    assert sum(g["count"] for g in body["groups"]) == 2
    del a
    full = (
        await client.get(
            URL, params={"group_by": group_by, "show_empty": "true"}, headers=ws.headers()
        )
    ).json()
    assert len(full["groups"]) >= 4


async def test_group_counts_cover_the_whole_filtered_set_not_just_the_page(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    customer = await make_party(client, ws)
    for _ in range(3):
        await make_shipment(client, ws, customer)
    body = (
        await client.get(URL, params={"group_by": "phase", "limit": 1}, headers=ws.headers())
    ).json()
    assert len(body["items"]) == 1
    assert body["groups"][0]["count"] == 3
    assert len(body["groups"][0]["items"]) == 1
    assert body["next_cursor"] is not None


async def test_group_by_risk_and_customer(client: httpx.AsyncClient, ws: Workspace) -> None:
    zed = await make_party(client, ws, name="Zed Synthetic")
    abc = await make_party(client, ws, name="Abc Synthetic")
    await make_shipment(client, ws, zed)
    s = await make_shipment(client, ws, abc)
    await add_line(client, ws, s["id"], value_amount="10", value_currency="USD")
    await add_line(client, ws, s["id"], value_amount="5", value_currency="USD")

    risk = (
        await client.get(URL, params={"group_by": "risk", "show_empty": True}, headers=ws.headers())
    ).json()
    assert [(g["key"], g["count"]) for g in risk["groups"]] == [
        ("blocking", 0),
        ("watch", 0),
        ("on_track", 2),
    ]
    by_customer = (
        await client.get(URL, params={"group_by": "customer"}, headers=ws.headers())
    ).json()
    assert [(g["label"], g["count"]) for g in by_customer["groups"]] == [
        ("Abc Synthetic", 1),
        ("Zed Synthetic", 1),
    ]
    assert by_customer["groups"][0]["key"] == abc
    assert by_customer["groups"][0]["totals"] == [{"currency": "USD", "amount": "15.0000"}]
    assert Decimal(by_customer["groups"][0]["totals"][0]["amount"]) == Decimal(15)


async def test_list_is_tenant_scoped(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    mine = await make_shipment(client, ws)
    await make_shipment(client, other_ws)
    assert await refs(client, ws) == {mine["ref"]}
    grouped = (await client.get(URL, params={"group_by": "phase"}, headers=ws.headers())).json()
    assert sum(g["count"] for g in grouped["groups"]) == 1


# ---------------------------------------------------------------- entity_id (#1009)


async def _stored_entity(ws: Workspace, shipment_id: str) -> str:
    async with tenant_session(system_ctx(ws), ws.sessions) as s:
        row = (
            await s.execute(
                text("SELECT entity_id FROM shipments WHERE id = :id"), {"id": shipment_id}
            )
        ).one()
    return str(row.entity_id)


async def test_detail_and_list_carry_the_stored_entity_id(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    stored = await _stored_entity(ws, s["id"])
    assert s["entity_id"] == stored
    detail = await client.get(f"{URL}/{s['id']}", headers=ws.headers())
    assert detail.json()["entity_id"] == stored
    listed = await client.get(URL, headers=ws.headers())
    assert [i["entity_id"] for i in listed.json()["items"] if i["id"] == s["id"]] == [stored]


async def test_patch_cannot_change_entity_id(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await make_shipment(client, ws)
    stored = await _stored_entity(ws, s["id"])
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"entity_id": "01936f1e-0000-7000-8000-0000000000ff"},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    assert r.status_code == 422, r.text
    assert await _stored_entity(ws, s["id"]) == stored
