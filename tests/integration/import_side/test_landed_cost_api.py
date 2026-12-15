"""Landed cost of an import shipment over HTTP (#103, BM-119, SHP-23): AC1-AC7 on the real
database. Shipments and lines go through the API; the declaration with its duty lines, the freight
quote and the customs job charges are built through the ORM (their own APIs are tested elsewhere)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.constants import ActorType, Role, TradeDirection
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.customs import (
    CustomsDeclaration,
    CustomsDeclarationLine,
    CustomsJob,
    CustomsJobCharge,
)
from app.models.freight import FreightQuote, FreightQuoteLine
from app.models.import_side import CustomsDutyLine
from app.models.shipment import ShipmentLine
from tests.integration.conftest import Workspace
from tests.integration.platform_access.support import create_role, member_with_role
from tests.integration.shipments.conftest import add_line, make_party, make_shipment

pytestmark = pytest.mark.asyncio
API = "/api/v1/shipments"
T0 = clock.now().replace(microsecond=0)
D = Decimal


def ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM, actor_id=None)


async def ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, r.text
    data: dict[str, Any] = r.json()
    return data


def code(r: httpx.Response) -> str | None:
    details = r.json().get("details") or {}
    value = details.get("code")
    return str(value) if value is not None else None


def url(shipment_id: str, basis: str | None = None) -> str:
    return f"{API}/{shipment_id}/landed-cost" + (f"?basis={basis}" if basis else "")


async def import_with_lines(
    client: httpx.AsyncClient, ws: Workspace, *lines: dict[str, Any], direction: str = "import"
) -> tuple[str, list[str]]:
    shipment = await make_shipment(client, ws, trade_direction=direction)
    ids = [str((await add_line(client, ws, shipment["id"], **body))["id"]) for body in lines]
    return str(shipment["id"]), ids


def inr_line(value: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "value_amount": value,
        "value_currency": "INR",
        "quantity": "10000",
        "quantity_unit": "KGM",
        "net_weight": "10000",
        "gross_weight": "10000",
        "weight_unit": "KGM",
    }
    body.update(overrides)
    return body


async def add_costs(
    client: httpx.AsyncClient,
    ws: Workspace,
    shipment_id: str,
    *,
    insurance: str | None = "5000",
    charges: tuple[tuple[str, str, str], ...] = (("Agency fee", "10000", "INR"),),
) -> dict[str, uuid.UUID]:
    """A CN -> IN bill of entry with duty lines from #93 (BCD and SWS not recoverable, IGST
    recoverable), a selected freight quote and the customs job's charges."""
    provider = uuid.UUID(await make_party(client, ws, name="Synthetic Forwarder"))
    sid = uuid.UUID(shipment_id)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        declaration = CustomsDeclaration(
            tenant_id=ws.tenant_id,
            shipment_id=sid,
            country="IN",
            type_code="BILL_OF_ENTRY",
            trade_direction=TradeDirection.IMPORT,
            status="filed",
            status_since=T0,
            number="7654321",
            declaration_date=date(2026, 12, 1),
            base_currency="INR",
            currency="INR",
            value_basis="CIF",
            data={"insurance": {"amount": insurance, "currency": "INR"}} if insurance else {},
        )
        s.add(declaration)
        await s.flush()
        rows: list[CustomsDutyLine] = []
        for n, (bcd, sws, igst) in enumerate(
            (("45000", "4500", "116100"), ("30000", "3000", "77400")), start=1
        ):
            dl = CustomsDeclarationLine(
                tenant_id=ws.tenant_id,
                declaration_id=declaration.id,
                line_no=n,
                description=f"Synthetic resin grade {n}",
                value=D("600000") if n == 1 else D("400000"),
            )
            s.add(dl)
            await s.flush()
            for pos, (levy, amount, recoverable) in enumerate(
                (("BCD", bcd, False), ("SWS", sws, False), ("IGST", igst, True)), start=1
            ):
                rows.append(
                    CustomsDutyLine(
                        tenant_id=ws.tenant_id,
                        declaration_line_id=dl.id,
                        levy_code=levy,
                        levy_name=levy,
                        position=pos,
                        base_amount=D("1"),
                        amount=D(amount),
                        currency="INR",
                        recoverable=recoverable,
                        source="pack",
                    )
                )
        s.add_all(rows)
        quote = FreightQuote(
            tenant_id=ws.tenant_id,
            shipment_id=sid,
            provider_party_id=provider,
            origin="CNSHA",
            destination="INNSA",
            equipment="22G1",
            container_count=2,
            status="selected",
            received_at=T0,
        )
        rejected = FreightQuote(
            tenant_id=ws.tenant_id,
            shipment_id=sid,
            provider_party_id=provider,
            origin="CNSHA",
            destination="INNSA",
            equipment="22G1",
            container_count=2,
            status="received",
            received_at=T0,
        )
        s.add_all([quote, rejected])
        await s.flush()
        for q, ocean in ((quote, "20000"), (rejected, "1")):
            s.add_all(
                [
                    FreightQuoteLine(
                        tenant_id=ws.tenant_id,
                        quote_id=q.id,
                        line_no=1,
                        charge_code="OCEAN",
                        side="freight",
                        basis="per_container",
                        unit_amount=D(ocean),
                        quantity=2,
                        currency="INR",
                        amount=D(ocean) * 2,
                    ),
                    FreightQuoteLine(
                        tenant_id=ws.tenant_id,
                        quote_id=q.id,
                        line_no=2,
                        charge_code="THC",
                        side="destination",
                        basis="per_bl",
                        unit_amount=D("10000"),
                        quantity=1,
                        currency="INR",
                        amount=D("10000"),
                    ),
                ]
            )
        job = CustomsJob(tenant_id=ws.tenant_id, shipment_id=sid)
        s.add(job)
        await s.flush()
        s.add_all(
            [
                CustomsJobCharge(
                    tenant_id=ws.tenant_id,
                    job_id=job.id,
                    position=n,
                    description=desc,
                    currency=cur,
                    amount=D(amount),
                )
                for n, (desc, amount, cur) in enumerate(charges, start=1)
            ]
        )
        await s.flush()
        return {"declaration": declaration.id, "quote": quote.id}


async def test_ac1_cn_in_import_lines_tie_and_igst_is_only_recoverable(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    sid, [a_id, b_id] = await import_with_lines(client, ws, inr_line("600000"), inr_line("400000"))
    ids = await add_costs(
        client,
        ws,
        sid,
        charges=(("Agency fee", "10000", "INR"), ("Port THC", "5000", "INR")),
    )
    r = await client.get(url(sid), headers=ws.headers())
    read = await ok(r)
    assert (read["shipment_id"], read["currency"], read["basis"]) == (sid, "INR", "value")
    t = read["totals"]
    assert t == {
        "goods_value": "1000000.0000",
        "duty": "82500.0000",
        "non_recoverable_tax": "0.0000",
        "freight": "50000.0000",
        "insurance": "5000.0000",
        "broker": "10000.0000",
        "port": "5000.0000",
        "bank": "0.0000",
        "other": "0.0000",
        "landed_total": "1152500.0000",
    }
    assert read["recoverable_tax"] == "193500.0000"
    a, b = read["lines"]
    assert (a["line_id"], b["line_id"]) == (a_id, b_id)
    assert a["landed_total"] == "691500.0000"
    assert (a["landed_unit_cost"], a["unit"]) == ("69.1500", "KGM")
    for key, total in t.items():
        assert Decimal(a[key]) + Decimal(b[key]) == Decimal(total), key
    # IGST is in no cost column
    assert "193500" not in str(t)
    assert read["missing"] == ["bank"]
    assert (read["unconverted"], read["flags"]) == ([], [])
    freight = [s for s in read["sources"] if s["kind"] == "freight_quote"]
    assert freight == [
        {
            "kind": "freight_quote",
            "id": str(ids["quote"]),
            "amount": "50000.0000",
            "component": "freight",
            "rate": "1",
            "rate_date": None,
        }
    ]
    insurance = [s for s in read["sources"] if s["component"] == "insurance"]
    assert insurance == [
        {
            "kind": "customs_declaration",
            "id": str(ids["declaration"]),
            "amount": "5000.0000",
            "component": "insurance",
            "rate": "1",
            "rate_date": None,
        }
    ]
    # possible double counting is flagged, never excluded: the fixture's shipment is CIF (the
    # supplier's price includes freight and insurance) and the quote's destination THC may
    # overlap the customs job's charges
    assert read["warnings"] == [
        "freight_in_goods_value",
        "insurance_in_goods_value",
        "destination_charges_overlap",
    ]


async def test_ac2_weight_basis_mixed_units_and_missing_weight(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    sid, [a_id, _] = await import_with_lines(
        client,
        ws,
        inr_line("600000", net_weight="0.9", gross_weight="1", weight_unit="TNE"),
        inr_line("400000", net_weight="2900", gross_weight="3000", weight_unit="KGM"),
    )
    await add_costs(client, ws, sid)
    read = await ok(await client.get(url(sid, "weight"), headers=ws.headers()))
    assert [ln["freight"] for ln in read["lines"]] == ["12500.0000", "37500.0000"]
    assert read["basis"] == "weight"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        row = await s.get(ShipmentLine, uuid.UUID(a_id))
        assert row is not None
        row.gross_weight = None
    r = await client.get(url(sid, "weight"), headers=ws.headers())
    assert (r.status_code, code(r)) == (422, "landed_cost_basis_missing")
    assert r.json()["details"]["line_nos"] == [1]
    bad = await client.get(url(sid, "volume"), headers=ws.headers())
    assert bad.status_code == 422


async def test_ac3_and_ac4_unconverted_and_charge_classes(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    sid, _ = await import_with_lines(client, ws, inr_line("1000"))
    await add_costs(
        client,
        ws,
        sid,
        charges=(
            ("Port charges", "100", "INR"),
            ("THC", "200", "INR"),
            ("Agency fee", "300", "INR"),
            ("Delivery order", "700", "AED"),  # no AED rate is recorded
        ),
    )
    read = await ok(await client.get(url(sid), headers=ws.headers()))
    assert (read["totals"]["port"], read["totals"]["broker"]) == ("300.0000", "300.0000")
    [u] = read["unconverted"]
    assert (u["kind"], u["component"], u["amount"], u["currency"]) == (
        "customs_job_charge",
        "broker",
        "700.0000",
        "AED",
    )
    assert read["totals"]["landed_total"] == "139100.0000"  # the AED charge is left out


@pytest.mark.parametrize("resource", ["freight", "vendor_bill"])
async def test_ac5_export_is_409_and_hidden_costs_are_403(
    client: httpx.AsyncClient, ws: Workspace, resource: str
) -> None:
    export, _ = await import_with_lines(client, ws, inr_line("1000"), direction="export")
    r = await client.get(url(export), headers=ws.headers())
    assert (r.status_code, code(r)) == (409, "landed_cost_not_import")

    sid, _ = await import_with_lines(client, ws, inr_line("1000"))
    blind = await create_role(
        client,
        ws,
        {
            "name": "Finance without freight costs",
            "permissions": ["tenant:read", "trade:read", "finance:read"],
            "hidden_fields": [{"field_class": "cost", "resource": resource}],
        },
    )
    who = await member_with_role(client, ws, blind)
    hidden = await client.get(url(sid), headers=who)
    assert (hidden.status_code, code(hidden)) == (403, "costs_hidden")
    # without finance:read the route itself refuses
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(url(sid), headers=viewer)).status_code == 403
    finance = await ws.add_member(Role.FINANCE)
    assert (await client.get(url(sid), headers=finance)).status_code == 200
    assert (await client.get(url(sid))).status_code == 401


async def test_ac6_missing_lists_what_has_no_record(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    bare, _ = await import_with_lines(client, ws, inr_line("1000"))
    read = await ok(await client.get(url(bare), headers=ws.headers()))
    assert read["missing"] == ["duty", "freight", "insurance", "bank"]
    assert read["totals"]["landed_total"] == "1000.0000"
    sid, _ = await import_with_lines(client, ws, inr_line("1000"))
    await add_costs(client, ws, sid, insurance=None)
    read = await ok(await client.get(url(sid), headers=ws.headers()))
    assert read["missing"] == ["insurance", "bank"]


async def test_ac7_tenant_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    sid, _ = await import_with_lines(client, ws, inr_line("1000"))
    await add_costs(client, ws, sid)
    assert (await client.get(url(sid), headers=ws.headers())).status_code == 200
    assert (await client.get(url(sid), headers=other_ws.headers())).status_code == 404
    assert (await client.get(url(str(uuid.uuid4())), headers=ws.headers())).status_code == 404


async def test_quantity_basis_in_units_that_dont_convert_is_422(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    sid, _ = await import_with_lines(
        client,
        ws,
        inr_line("600000", quantity="10", quantity_unit="C62"),
        inr_line("400000", quantity="3000", quantity_unit="KGM"),
    )
    await add_costs(client, ws, sid)
    r = await client.get(url(sid, "quantity"), headers=ws.headers())
    assert (r.status_code, code(r)) == (422, "landed_cost_mixed_units")
    assert r.json()["details"]["units"] == ["C62", "KGM"]
    assert (await client.get(url(sid, "value"), headers=ws.headers())).status_code == 200


async def test_freight_bill_shares_replace_quote_until_cancelled(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    first, _ = await import_with_lines(client, ws, inr_line("10000"))
    second, _ = await import_with_lines(client, ws, inr_line("20000"))
    await add_costs(client, ws, first)
    supplier = await make_party(client, ws, name="Local freight", roles=["freight_forwarder"])
    bills = "/api/v1/vendor-bills"

    async def create(currency: str) -> str:
        response = await client.post(
            bills,
            headers=ws.headers(),
            json={
                "kind": "service",
                "supplier_id": supplier,
                "supplier_bill_number": f"FR-{currency}",
                "bill_date": T0.date().isoformat(),
                "currency": currency,
                "lines": [
                    {
                        "cost_category": "freight",
                        "description": "Shared freight",
                        "amount": "1000",
                        "allocations": [
                            {"shipment_id": first, "amount": "300"},
                            {"shipment_id": second, "amount": "700"},
                        ],
                    },
                    {
                        "cost_category": "freight",
                        "description": "Partly allocated",
                        "amount": "500",
                        "allocations": [{"shipment_id": first, "amount": "100"}],
                    },
                    {
                        "cost_category": "port",
                        "description": "Separate port cost",
                        "amount": "200",
                        "allocations": [{"shipment_id": first, "amount": "200"}],
                    },
                ],
            },
        )
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    async def move(bill: str, status: str) -> None:
        body = {"to": status}
        if status == "cancelled":
            body["reason"] = "Incorrect freight charge"
        await ok(await client.post(f"{bills}/{bill}/transitions", headers=ws.headers(), json=body))

    async def read(sid: str) -> dict[str, Any]:
        return await ok(await client.get(url(sid), headers=ws.headers()))

    bill = await create("INR")
    assert (await read(first))["totals"]["freight"] == "50000.0000"
    await move(bill, "approved")
    result = await read(first)
    assert result["totals"]["freight"] == "400.0000"
    assert not any(s["kind"] == "freight_quote" for s in result["sources"])
    [source] = [s for s in result["sources"] if s["kind"] == "vendor_bill"]
    assert source["id"] == bill
    assert (await read(second))["totals"]["freight"] == "700.0000"

    foreign = await create("AED")
    await move(foreign, "approved")
    result = await read(first)
    assert result["totals"]["freight"] == "400.0000"
    [missing] = result["unconverted"]
    assert (missing["id"], missing["currency"], missing["amount"]) == (foreign, "AED", "400.0000")
    await move(bill, "cancelled")
    assert (await read(first))["totals"]["freight"] == "0.0000"
    await move(foreign, "cancelled")
    assert (await read(first))["totals"]["freight"] == "50000.0000"
    assert "freight" in (await read(second))["missing"]


async def test_allocated_bank_charges_count_once_alongside_freight(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    sid, _ = await import_with_lines(
        client, ws, inr_line("84000", quantity="400", net_weight="400", gross_weight="410")
    )
    second, _ = await import_with_lines(client, ws, inr_line("20000"))
    supplier = await make_party(client, ws, name="Synthetic Logistics", roles=["freight_forwarder"])
    bills = "/api/v1/vendor-bills"
    h = ws.headers()
    response = await client.post(
        bills,
        headers=h,
        json={
            "kind": "service",
            "supplier_id": supplier,
            "supplier_bill_number": "SYN-FEES",
            "currency": "INR",
            "bill_date": T0.date().isoformat(),
            "lines": [
                {
                    "cost_category": "freight",
                    "description": "Freight",
                    "amount": "15000",
                    "allocations": [{"shipment_id": sid, "amount": "15000"}],
                },
                {
                    "cost_category": "bank_charges",
                    "description": "Transfer fees",
                    "amount": "600",
                    "allocations": [
                        {"shipment_id": sid, "amount": "500"},
                        {"shipment_id": second, "amount": "100"},
                    ],
                },
            ],
        },
    )
    assert response.status_code == 201, response.text
    bill = response.json()["id"]
    transition = f"{bills}/{bill}/transitions"

    async def read(shipment: str) -> dict[str, Any]:
        return await ok(await client.get(url(shipment, "quantity"), headers=h))

    assert "bank" in (await read(sid))["missing"]
    await ok(await client.post(transition, headers=h, json={"to": "approved"}))
    data = await read(sid)
    assert data == await read(sid)
    assert data["totals"]["bank"] == "500.0000"
    assert data["totals"]["freight"] == "15000.0000"
    assert data["totals"]["landed_total"] == "99500.0000"
    assert data["lines"][0]["landed_unit_cost"] == "248.7500"
    assert "bank" not in data["missing"]
    assert sorted(s["component"] for s in data["sources"] if s["id"] == bill) == ["bank", "freight"]
    assert (await read(second))["totals"]["bank"] == "100.0000"
    assert (await client.get(url(sid), headers=other_ws.headers())).status_code == 404
    await ok(
        await client.post(
            transition, headers=h, json={"to": "cancelled", "reason": "Synthetic reversal"}
        )
    )
    assert "bank" in (await read(sid))["missing"]
    assert (await read(second))["totals"]["bank"] == "0.0000"
