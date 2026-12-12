"""Duty and tax on an import declaration over HTTP (#93, BM-114, CUS-07): AC1-AC8 on the real
database. Declarations are built through the ORM because the pack's declaration form takes no
freight, insurance or levy rates yet (they live in `data`, see the service)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.constants import ActorType, Role, TradeDirection
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.audit import AuditLog, DomainEvent
from app.models.customs import CustomsDeclaration, CustomsDeclarationLine
from app.models.import_side import CustomsDutyLine
from app.packs.in_.facts import CUSTOMS_VALUE_RULES
from tests.integration.conftest import Workspace
from tests.integration.customs.conftest import API, code, make_shipment, match, ok

pytestmark = pytest.mark.asyncio
URL = f"{API}/customs-declarations"
T0 = clock.now().replace(microsecond=0)
IN_RECOVERABLE = {lv.code: lv.recoverable for lv in CUSTOMS_VALUE_RULES[0].levies}


def ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM, actor_id=None)


async def import_shipment(client: httpx.AsyncClient, ws: Workspace) -> str:
    return str((await make_shipment(client, ws, trade_direction="import"))["id"])


async def boe(
    client: httpx.AsyncClient,
    ws: Workspace,
    *,
    values: tuple[str, ...] = ("1000000",),
    rates: dict[str, str] | None = None,
    direction: str = "import",
    status: str = "draft",
    country: str = "IN",
    currency: str | None = "INR",
    base_currency: str = "INR",
    exchange_rate: str | None = None,
    value_basis: str = "CIF",
    data: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """A declaration with one line per value, each carrying `levy_rates`; returns its id and the
    line ids in order."""
    shipment_id = uuid.UUID(await import_shipment(client, ws))
    filed = status != "draft"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        declaration = CustomsDeclaration(
            tenant_id=ws.tenant_id,
            shipment_id=shipment_id,
            country=country,
            type_code="BILL_OF_ENTRY",
            trade_direction=TradeDirection(direction),
            status=status,
            status_since=T0,
            number="1234567" if filed else None,
            declaration_date=date(2026, 12, 1) if filed else None,
            base_currency=base_currency,
            currency=currency,
            exchange_rate=Decimal(exchange_rate) if exchange_rate else None,
            value_basis=value_basis,
            cancel_reason="Synthetic" if status == "cancelled" else None,
            data=data or {},
        )
        s.add(declaration)
        await s.flush()
        rows = [
            CustomsDeclarationLine(
                tenant_id=ws.tenant_id,
                declaration_id=declaration.id,
                line_no=n,
                description=f"Synthetic resin grade {n}",
                value=Decimal(value),
                data={"levy_rates": rates} if rates is not None else {},
            )
            for n, value in enumerate(values, start=1)
        ]
        s.add_all(rows)
        await s.flush()
        return str(declaration.id), [str(r.id) for r in rows]


async def set_data(ws: Workspace, declaration_id: str, data: dict[str, Any]) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        row = await s.get(CustomsDeclaration, uuid.UUID(declaration_id))
        assert row is not None
        row.data = data


async def compute(
    client: httpx.AsyncClient, ws: Workspace, declaration_id: str, version: int = 1
) -> httpx.Response:
    return await client.post(
        f"{URL}/{declaration_id}/duties/compute", headers={**ws.headers(), **match(version)}
    )


async def put(
    client: httpx.AsyncClient,
    ws: Workspace,
    declaration_id: str,
    line_id: str,
    levy: str,
    amount: str,
    reason: str = "Advance Authorisation 0310000001",
    version: int = 1,
) -> httpx.Response:
    return await client.put(
        f"{URL}/{declaration_id}/duties/{line_id}/{levy}",
        json={"amount": amount, "reason": reason},
        headers={**ws.headers(), **match(version)},
    )


def totals(result: dict[str, Any]) -> dict[str, str]:
    return {t["levy_code"]: t["amount"] for t in result["totals"]}


async def test_ac1_india_import_levies_in_the_packs_order(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "7.5", "IGST": "18"})
    r = await compute(client, ws, did)
    result = await ok(r)
    assert r.headers["ETag"] == 'W/"2"'  # a duty write moves the declaration's version
    assert result["declaration_id"] == did
    assert (result["currency"], result["basis"]) == ("INR", "CIF")
    assert result["value_total"] == "1000000.0000"
    assert totals(result) == {
        "BCD": "75000.0000",
        "SWS": "7500.0000",
        "IGST": "194850.0000",
    }
    assert result["duty_payable"] == "277350.0000"
    # recovery as the pack states it (None for a levy it says nothing about)
    assert {t["levy_code"]: t["recoverable"] for t in result["totals"]} == IN_RECOVERABLE
    expected_recoverable = sum(
        Decimal(amount) for code_, amount in totals(result).items() if IN_RECOVERABLE[code_] is True
    )
    assert Decimal(result["recoverable_tax"]) == expected_recoverable
    assert result["fact_status"] == "verified"
    [line] = result["lines"]
    assert (line["line_id"], line["line_no"]) == (line_id, 1)
    assert line["customs_value"] == "1000000.0000"
    bcd, sws, igst = line["duties"]
    assert (bcd["levy_code"], bcd["rate"], bcd["base_amount"]) == ("BCD", "7.5000", "1000000.0000")
    assert (sws["rate"], sws["base_amount"], sws["amount"]) == (
        "10.0000",
        "75000.0000",
        "7500.0000",
    )
    assert (igst["base_amount"], igst["rate"]) == ("1082500.0000", "18.0000")
    assert {d["source"] for d in line["duties"]} == {"pack"}
    assert [d["position"] for d in line["duties"]] == [1, 2, 3]
    # the stored result reads the same
    got = await client.get(f"{URL}/{did}/duties", headers=ws.headers())
    assert (await ok(got)) == result
    assert got.headers["ETag"] == 'W/"2"'


async def test_compute_twice_replaces_the_computed_rows(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(client, ws, values=("1000", "2000"), rates={"BCD": "5", "IGST": "18"})
    first = await ok(await compute(client, ws, did))
    second = await ok(await compute(client, ws, did, version=2))
    assert totals(first) == totals(second)
    assert first["duty_payable"] == second["duty_payable"] == "734.7000"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        rows = (await s.execute(select(CustomsDutyLine))).scalars().all()
    assert len(rows) == 6  # 2 lines x 3 levies, none doubled


async def test_a_stored_result_before_any_compute_is_empty(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws)
    result = await ok(await client.get(f"{URL}/{did}/duties", headers=ws.headers()))
    assert result["totals"] == []
    assert result["duty_payable"] == "0.0000"
    assert result["fact_status"] is None
    assert result["lines"][0]["line_id"] == line_id
    assert result["lines"][0]["duties"] == []


async def test_ac2_fob_declared_under_a_cif_pack_needs_freight_and_insurance(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    rates = {"BCD": "10", "IGST": "18"}
    did, [first, second] = await boe(
        client, ws, values=("600000", "400000"), rates=rates, value_basis="FOB"
    )
    missing = await compute(client, ws, did)
    assert missing.status_code == 422
    assert code(missing) == "customs_value_addition_missing"
    assert "freight" in missing.json()["detail"]
    # insurance still missing: it is named
    await set_data(ws, did, {"freight": {"amount": "50000", "currency": "INR"}})
    still = await compute(client, ws, did)
    assert code(still) == "customs_value_addition_missing"
    assert "insurance" in still.json()["detail"]
    await set_data(
        ws,
        did,
        {
            "freight": {"amount": "50000", "currency": "INR"},
            "insurance": {"amount": "10000", "currency": "INR"},
        },
    )
    result = await ok(await compute(client, ws, did))
    values = {ln["line_id"]: ln["customs_value"] for ln in result["lines"]}
    assert values == {first: "636000.0000", second: "424000.0000"}  # 36,000 and 24,000 added
    assert result["value_total"] == "1060000.0000"
    bcd = [ln["duties"][0]["amount"] for ln in result["lines"]]
    assert bcd == ["63600.0000", "42400.0000"]


async def test_ac2_a_declared_cfr_needs_only_insurance_and_cif_nothing(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    rates = {"BCD": "10", "IGST": "18"}
    cfr, _ = await boe(client, ws, rates=rates, value_basis="CFR")
    assert code(await compute(client, ws, cfr)) == "customs_value_addition_missing"
    await set_data(ws, cfr, {"insurance": {"amount": "500", "currency": "INR"}})
    assert (await ok(await compute(client, ws, cfr)))["value_total"] == "1000500.0000"
    cif, _ = await boe(client, ws, rates=rates, value_basis="CIF")
    assert (await ok(await compute(client, ws, cif)))["value_total"] == "1000000.0000"


async def test_additions_in_the_declaration_currency_are_converted(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(
        client,
        ws,
        values=("1000",),
        rates={"BCD": "10", "IGST": "18"},
        currency="USD",
        exchange_rate="84.5",
        value_basis="FOB",
        data={
            "freight": {"amount": "100", "currency": "USD"},
            "insurance": {"amount": "1000", "currency": "INR"},
        },
    )
    result = await ok(await compute(client, ws, did))
    assert result["lines"][0]["customs_value"] == "93950.0000"  # 84,500 + 8,450 + 1,000
    await set_data(
        ws,
        did,
        {
            "freight": {"amount": "1", "currency": "EUR"},
            "insurance": {"amount": "1", "currency": "INR"},
        },
    )
    r = await compute(client, ws, did, version=2)
    assert (r.status_code, code(r)) == (422, "customs_value_currency")


async def test_a_foreign_declaration_needs_its_exchange_rate(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(client, ws, rates={"BCD": "5", "IGST": "18"}, currency="USD")
    r = await compute(client, ws, did)
    assert r.status_code == 422
    assert code(r) == "exchange_rate_missing"


async def test_ac3_a_missing_rate_names_the_line_and_the_levy(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(client, ws, values=("1000", "2000"), rates={"IGST": "18"})
    r = await compute(client, ws, did)
    assert r.status_code == 422
    assert code(r) == "levy_rate_missing"
    body = r.json()
    assert "Line 1" in body["detail"]
    assert "BCD" in body["detail"]
    assert body["details"]["levy"] == "BCD"
    assert body["details"]["line_no"] == 1
    # nothing was stored
    got = await ok(await client.get(f"{URL}/{did}/duties", headers=ws.headers()))
    assert got["totals"] == []


async def test_ac4_a_three_decimal_currency_keeps_three_decimals(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(
        client,
        ws,
        values=("100.1234",),
        rates={"BCD": "1", "IGST": "0"},
        currency="KWD",
        base_currency="KWD",
    )
    result = await ok(await compute(client, ws, did))
    assert result["currency"] == "KWD"
    assert result["lines"][0]["customs_value"] == "100.1230"
    assert totals(result)["BCD"] == "1.0010"  # 1.00123 to 3 places; two places would give 1.00


async def test_ac5_an_entered_amount_survives_a_recompute_and_is_audited(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "7.5", "IGST": "18"})
    await ok(await compute(client, ws, did))
    r = await put(client, ws, did, line_id, "bcd", "0", version=2)
    result = await ok(r)
    assert r.headers["ETag"] == 'W/"3"'
    assert totals(result) == {"BCD": "0.0000", "SWS": "0.0000", "IGST": "180000.0000"}
    assert result["duty_payable"] == "180000.0000"
    bcd = result["lines"][0]["duties"][0]
    assert (bcd["source"], bcd["rate"], bcd["amount"]) == ("entered", None, "0.0000")
    # a recompute keeps it
    again = await ok(await compute(client, ws, did, version=3))
    assert totals(again) == totals(result)
    assert again["lines"][0]["duties"][0]["source"] == "entered"
    # a new amount replaces the old override
    changed = await ok(
        await put(client, ws, did, line_id, "BCD", "1000", reason="Changed", version=4)
    )
    assert changed["totals"][0]["amount"] == "1000.0000"
    async with tenant_session(ctx(ws), ws.sessions) as s:
        audit = (
            (
                await s.execute(
                    select(AuditLog)
                    .where(AuditLog.subject_id == uuid.UUID(did))
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )
        events = (
            (await s.execute(select(DomainEvent).where(DomainEvent.subject_id == uuid.UUID(did))))
            .scalars()
            .all()
        )
        rows = (await s.execute(select(CustomsDutyLine))).scalars().all()
    reasons = [a.changes["reason"]["to"] for a in audit if "reason" in a.changes]
    assert reasons == ["Advance Authorisation 0310000001", "Changed"]
    assert sorted(e.type for e in events).count("customs_declaration.duty_overridden") == 2
    assert sorted(e.type for e in events).count("customs_declaration.duties_computed") == 2
    assert len(rows) == 3


async def test_an_override_before_any_compute_creates_the_entered_row(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "7.5", "IGST": "18"})
    result = await ok(await put(client, ws, did, line_id, "IGST", "100"))
    assert totals(result)["IGST"] == "100.0000"
    assert totals(result)["BCD"] == "75000.0000"


async def test_override_validation(client: httpx.AsyncClient, ws: Workspace) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "7.5", "IGST": "18"})
    assert (await put(client, ws, did, str(uuid.uuid4()), "BCD", "1")).status_code == 404
    unknown = await put(client, ws, did, line_id, "NOPE", "1")
    assert (unknown.status_code, code(unknown)) == (422, "duty_levy_unknown")
    precise = await put(client, ws, did, line_id, "BCD", "1.005")
    assert (precise.status_code, code(precise)) == (422, "duty_amount_precision")
    negative = await put(client, ws, did, line_id, "BCD", "-1")
    assert negative.status_code == 422
    no_reason = await client.put(
        f"{URL}/{did}/duties/{line_id}/BCD",
        json={"amount": "1", "reason": " "},
        headers={**ws.headers(), **match(1)},
    )
    assert no_reason.status_code == 422


async def test_ac6_an_export_declaration_is_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, direction="export", rates={"BCD": "5", "IGST": "1"})
    r = await compute(client, ws, did)
    assert (r.status_code, code(r)) == (409, "declaration_not_import")
    p = await put(client, ws, did, line_id, "BCD", "1")
    assert (p.status_code, code(p)) == (409, "declaration_not_import")


@pytest.mark.parametrize("status", ["cleared", "completed", "cancelled"])
async def test_ac6_a_cleared_declaration_is_locked_even_with_a_stale_etag(
    client: httpx.AsyncClient, ws: Workspace, status: str
) -> None:
    did, [line_id] = await boe(client, ws, status=status, rates={"BCD": "5", "IGST": "1"})
    r = await compute(client, ws, did, version=99)  # status is answered before the version
    assert (r.status_code, code(r)) == (409, "declaration_locked")
    p = await put(client, ws, did, line_id, "BCD", "1", version=99)
    assert (p.status_code, code(p)) == (409, "declaration_locked")
    # the stored duties can still be read
    assert (await client.get(f"{URL}/{did}/duties", headers=ws.headers())).status_code == 200


async def test_ac6_a_filed_declaration_can_be_recomputed(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(client, ws, status="filed", rates={"BCD": "5", "IGST": "18"})
    assert (await compute(client, ws, did)).status_code == 200


async def test_ac6_a_stale_or_missing_if_match(client: httpx.AsyncClient, ws: Workspace) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "5", "IGST": "18"})
    stale = await compute(client, ws, did, version=7)
    assert stale.status_code == 412
    assert stale.json()["details"]["current_version"] == 1
    assert (await put(client, ws, did, line_id, "BCD", "1", version=7)).status_code == 412
    no_header = await client.post(f"{URL}/{did}/duties/compute", headers=ws.headers())
    assert no_header.status_code == 428
    assert (
        await client.put(
            f"{URL}/{did}/duties/{line_id}/BCD",
            json={"amount": "1", "reason": "x"},
            headers=ws.headers(),
        )
    ).status_code == 428


async def test_ac7_a_pack_without_a_customs_value_rule(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, country="ZZ", rates={"BCD": "5"})
    r = await compute(client, ws, did)
    assert (r.status_code, code(r)) == (422, "customs_value_rule_missing")
    assert "no import valuation yet" in r.json()["detail"]
    p = await put(client, ws, did, line_id, "BCD", "1")
    assert (p.status_code, code(p)) == (422, "customs_value_rule_missing")
    # the stored read has nothing to show but doesn't fail
    got = await ok(await client.get(f"{URL}/{did}/duties", headers=ws.headers()))
    assert (got["basis"], got["totals"]) == (None, [])


async def test_a_line_without_a_value_is_refused(client: httpx.AsyncClient, ws: Workspace) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "5", "IGST": "18"})
    async with tenant_session(ctx(ws), ws.sessions) as s:
        row = await s.get(CustomsDeclarationLine, uuid.UUID(line_id))
        assert row is not None
        row.value = None
    r = await compute(client, ws, did)
    assert (r.status_code, code(r)) == (422, "duty_line_value_missing")


async def test_ac8_permissions_and_tenants(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "5", "IGST": "18"})
    await ok(await compute(client, ws, did))
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(f"{URL}/{did}/duties", headers=viewer)).status_code == 200
    denied = await client.post(f"{URL}/{did}/duties/compute", headers={**viewer, **match(1)})
    assert denied.status_code == 403
    denied_put = await client.put(
        f"{URL}/{did}/duties/{line_id}/BCD",
        json={"amount": "1", "reason": "x"},
        headers={**viewer, **match(1)},
    )
    assert denied_put.status_code == 403
    ops = await ws.add_member(Role.OPERATIONS)
    assert (
        await client.post(f"{URL}/{did}/duties/compute", headers={**ops, **match(2)})
    ).status_code == 200
    other = other_ws.headers()
    assert (await client.get(f"{URL}/{did}/duties", headers=other)).status_code == 404
    assert (
        await client.post(f"{URL}/{did}/duties/compute", headers={**other, **match(1)})
    ).status_code == 404
    leak = await client.put(
        f"{URL}/{did}/duties/{line_id}/BCD",
        json={"amount": "1", "reason": "x"},
        headers={**other, **match(1)},
    )
    assert leak.status_code == 404
    missing = await client.get(f"{URL}/{uuid.uuid4()}/duties", headers=ws.headers())
    assert missing.status_code == 404


async def test_two_writers_with_the_same_etag_the_second_gets_412(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, [line_id] = await boe(client, ws, rates={"BCD": "5", "IGST": "18"})
    first = await put(client, ws, did, line_id, "BCD", "10", version=1)
    assert first.status_code == 200
    assert first.headers["ETag"] == 'W/"2"'
    second = await put(client, ws, did, line_id, "BCD", "20", version=1)
    assert second.status_code == 412
    assert second.json()["details"]["current_version"] == 2
    stale_compute = await compute(client, ws, did, version=1)
    assert stale_compute.status_code == 412
    # the declaration itself carries the new version
    got = await client.get(f"{URL}/{did}/duties", headers=ws.headers())
    assert got.headers["ETag"] == 'W/"2"'


async def test_the_stored_read_keeps_the_customs_value_of_the_last_compute(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    did, _ = await boe(
        client,
        ws,
        rates={"BCD": "5", "IGST": "18"},
        value_basis="FOB",
        data={
            "freight": {"amount": "100", "currency": "INR"},
            "insurance": {"amount": "50", "currency": "INR"},
        },
    )
    await ok(await compute(client, ws, did))
    await set_data(ws, did, {})  # the declaration changes afterwards
    got = await ok(await client.get(f"{URL}/{did}/duties", headers=ws.headers()))
    assert got["lines"][0]["customs_value"] == "1000150.0000"
    assert got["value_total"] == "1000150.0000"
