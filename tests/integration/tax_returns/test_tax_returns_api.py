"""The IGST refund pre-check end to end (#864): GSTR-1 uploads (versions, idempotency, errors),
their lines, the check of the open IGST refund claims, permissions, entity scope and tenant
isolation. All data is synthetic (GSTINs from `tests/packs/gstr1_samples.py`)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.company import CompanyRegistration
from app.repositories.entity import LegalEntityRepository
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.customs.conftest import sb_body
from tests.integration.masters.support import member_headers
from tests.integration.payments.money_support import ctx, rows
from tests.integration.payments.support import (
    API,
    INCENTIVES,
    NOW,
    customer,
    invoice,
    ok,
    sales_order,
    shipment,
)
from tests.packs.gstr1_samples import GSTIN, OTHER_GSTIN, dump, example, gstr1

UPLOADS = f"{API}/tax-returns/uploads"
CHECKS = f"{API}/tax-returns/checks"
KIND = "IN_GSTR1"
PERIOD = "2026-11"


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):  # 2026-12-01: November 2026 is the last full month
        yield


# ---------------------------------------------------------------- builders


async def register(
    ws: Workspace, number: str, *, entity_id: uuid.UUID | None = None, country: str = "IN"
) -> uuid.UUID:
    """A live GSTIN registration on the entity (default: the workspace's default entity), straight
    into the table."""
    async with tenant_session(ctx(ws), ws.sessions) as s:
        if entity_id is None:
            entity_id = (await LegalEntityRepository(s).default()).id
        reg = CompanyRegistration(
            tenant_id=ws.tenant_id,
            entity_id=entity_id,
            country=country,
            type_code="GSTIN",
            number=number,
            print_on_documents=False,
        )
        s.add(reg)
        await s.flush()
        return entity_id


async def second_entity(client: httpx.AsyncClient, ws: Workspace) -> uuid.UUID:
    body = {
        "code": f"G{uuid.uuid4().hex[:4].upper()}",
        "legal_name": f"Synthetic Gujarat Exports {uuid.uuid4().hex[:6]}",
        "country": "IN",
        "base_currency": "INR",
        "timezone": "Asia/Kolkata",
    }
    return uuid.UUID(
        ok(await client.post(f"{API}/entities", json=body, headers=ws.headers()), 201)["id"]
    )


def upload(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    data: bytes,
    *,
    kind_code: str = KIND,
    filename: str = "GSTR1_112026.json",
) -> Any:
    return client.post(
        UPLOADS,
        data={"kind_code": kind_code},
        files={"file": (filename, data, "application/json")},
        headers=headers,
    )


def problem(r: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert r.status_code == status, r.text
    details: dict[str, Any] = r.json()["details"]
    assert details["code"] == code, details
    return details


async def count(ws: Workspace, sql: str, **params: Any) -> int:
    [(n,)] = await rows(ws, sql, **params)
    return int(n)


async def footprint(ws: Workspace) -> tuple[int, int, int]:
    return (
        await count(ws, "SELECT count(*) FROM tax_return_uploads"),
        await count(ws, "SELECT count(*) FROM tax_return_lines"),
        await count(ws, "SELECT count(*) FROM domain_events WHERE type = 'tax_return.uploaded'"),
    )


def sb_number() -> str:
    return f"7{uuid.uuid4().int % 1_000_000:06d}"


async def igst_claim(
    client: httpx.AsyncClient,
    ws: Workspace,
    *,
    issue_date: str = "2026-11-05",
    sb_date: str = "2026-11-07",
    port: str = "INNSA1",
    igst: str = "180000.00",
) -> dict[str, Any]:
    """An issued invoice, its shipment's filed IGST-paid shipping bill and the IGST refund claim
    the bill opens (#703)."""
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    ship = await shipment(client, ws, cust, so["id"])
    inv = await invoice(client, ws, so["id"], shipment_id=ship["id"], issue_date=issue_date)
    body = sb_body(
        ship["id"],
        number=sb_number(),
        declaration_date=sb_date,
        customs_office=port,
        data={"sb_type": "drawback", "igst_status": "igst_paid", "igst_amount": igst},
    )
    sb = ok(await client.post(f"{API}/customs-declarations", json=body, headers=ws.headers()), 201)
    page = ok(
        await client.get(INCENTIVES, params={"shipment_id": ship["id"]}, headers=ws.headers())
    )
    claim = next(c for c in page["items"] if c["programme_code"] == "IGST_REFUND")
    assert claim["customs_declaration_id"] == sb["id"]
    return {"invoice": inv, "sb": sb, "claim": claim, "shipment": ship}


def line_for(made: dict[str, Any], **kw: Any) -> dict[str, Any]:
    """The GSTR-1 Table 6A invoice that matches the claim, with `kw` changed."""
    inv, sb = made["invoice"], made["sb"]

    def ddmmyyyy(iso: str) -> str:
        return date.fromisoformat(iso).strftime("%d-%m-%Y")

    values: dict[str, Any] = {
        "inum": inv["ref"],
        "idt": ddmmyyyy(inv["issue_date"]),
        "val": Decimal("1050000.00"),
        "sbpcode": sb["customs_office"],
        "sbnum": sb["number"],
        "sbdt": ddmmyyyy(sb["declaration_date"]),
        "itms": [
            {
                "txval": Decimal("1000000.00"),
                "rt": 18,
                "iamt": Decimal(made["sb"]["data"]["igst_amount"]),
                "csamt": 0,
            }
        ],
    }
    values.update(kw)
    return values


def extra_line(sbnum: str = "7809999") -> dict[str, Any]:
    return {
        "inum": "EXP/26-27/044",
        "idt": "18-11-2026",
        "val": Decimal("420000.00"),
        "sbpcode": "INNSA1",
        "sbnum": sbnum,
        "sbdt": "20-11-2026",
        "itms": [{"txval": Decimal("400000.00"), "rt": 18, "iamt": Decimal("72000.00")}],
    }


async def check(
    client: httpx.AsyncClient, headers: dict[str, str], **params: Any
) -> dict[str, Any]:
    q = {"kind_code": KIND, "period": PERIOD, **params}
    return ok(await client.get(CHECKS, params=q, headers=headers))


# ---------------------------------------------------------------- AC2: upload and versions


async def test_upload_stores_lines_audit_and_event(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    entity_id = await register(ws, GSTIN)
    body = example()
    body["gstin"] = GSTIN.lower()  # stored upper-cased
    data = dump(body)
    made = ok(await upload(client, ws.headers(), data), 201)
    assert made["entity_id"] == str(entity_id)
    assert (made["pack_code"], made["kind_code"], made["tax_id"], made["period"]) == (
        "IN",
        KIND,
        GSTIN,
        PERIOD,
    )
    assert (made["version"], made["superseded_at"], made["line_count"]) == (1, None, 2)
    assert made["filename"] == "GSTR1_112026.json"
    assert len(made["sha256"]) == 64
    assert made["created_by"] is not None
    assert await footprint(ws) == (1, 2, 1)
    [(kind, payload)] = await rows(
        ws, "SELECT type, payload FROM domain_events WHERE subject_id = :id", id=made["id"]
    )
    assert kind == "tax_return.uploaded"
    assert {
        k: payload[k] for k in ("upload_id", "kind_code", "period", "version", "line_count")
    } == {
        "upload_id": made["id"],
        "kind_code": KIND,
        "period": PERIOD,
        "version": 1,
        "line_count": 2,
    }
    assert payload["label"] == "Tax return uploaded"
    [(action, subject, summary)] = await rows(
        ws,
        "SELECT action, subject_type, summary FROM audit_log WHERE subject_id = :id",
        id=made["id"],
    )
    assert (action, subject) == ("create", "tax_return_upload")
    assert summary == "GSTR-1 (Table 6A exports) for 2026-11 uploaded (version 1, 2 export lines)"
    listed = ok(await client.get(UPLOADS, headers=ws.headers()))
    assert [u["id"] for u in listed["items"]] == [made["id"]]


async def test_reupload_supersedes_and_keeps_old_version(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await register(ws, GSTIN)
    v1 = ok(await upload(client, ws.headers(), dump(example())), 201)
    changed = example()
    del changed["exp"][0]["inv"][1]
    v2 = ok(await upload(client, ws.headers(), dump(changed)), 201)
    assert (v2["version"], v2["line_count"], v2["superseded_at"]) == (2, 1, None)
    assert v2["id"] != v1["id"]
    current = ok(await client.get(UPLOADS, params={"period": PERIOD}, headers=ws.headers()))
    assert [u["id"] for u in current["items"]] == [v2["id"]]
    every = ok(
        await client.get(UPLOADS, params={"include_superseded": "true"}, headers=ws.headers())
    )
    assert [u["id"] for u in every["items"]] == [v2["id"], v1["id"]]
    old = every["items"][1]
    assert old["superseded_at"] is not None
    assert old["version"] == 1
    old_lines = ok(await client.get(f"{UPLOADS}/{v1['id']}/lines", headers=ws.headers()))
    assert [ln["line_no"] for ln in old_lines["items"]] == [1, 2]
    # A third version of the same period numbers on from the highest.
    v3 = ok(await upload(client, ws.headers(), dump(example()), filename="again.json"), 201)
    assert v3["version"] == 3
    # Another period is its own series.
    other = ok(await upload(client, ws.headers(), dump(gstr1(fp="102026"))), 201)
    assert (other["period"], other["version"], other["line_count"]) == ("2026-10", 1, 0)
    filtered = ok(
        await client.get(
            UPLOADS, params={"kind_code": "in_gstr1", "period": "2026-10"}, headers=ws.headers()
        )
    )
    assert [u["id"] for u in filtered["items"]] == [other["id"]]


async def test_same_file_is_idempotent(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    data = dump(example())
    first = ok(await upload(client, ws.headers(), data), 201)
    again = ok(await upload(client, ws.headers(), data, filename="renamed.json"), 200)
    assert again == first
    assert await footprint(ws) == (1, 2, 1)
    assert (
        await count(ws, "SELECT count(*) FROM audit_log WHERE subject_id = :id", id=first["id"])
        == 1
    )


async def test_lines_listed_in_order(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    body = example()
    body["exp"].append({"exp_typ": "WOPAY", "inv": [extra_line("7808888")]})
    made = ok(await upload(client, ws.headers(), dump(body)), 201)
    url = f"{UPLOADS}/{made['id']}/lines"
    first = ok(await client.get(url, params={"limit": 2}, headers=ws.headers()))
    assert [ln["line_no"] for ln in first["items"]] == [1, 2]
    rest = ok(
        await client.get(
            url, params={"limit": 2, "cursor": first["next_cursor"]}, headers=ws.headers()
        )
    )
    assert [ln["line_no"] for ln in rest["items"]] == [3]
    assert rest["next_cursor"] is None
    one = first["items"][0]
    assert (one["invoice_number"], one["invoice_date"], one["currency"]) == (
        "EXP/26-27/041",
        "2026-11-05",
        "INR",
    )
    assert (one["declaration_number"], one["declaration_date"], one["port_code"]) == (
        "7801234",
        "2026-11-07",
        "INMUN1",
    )
    assert Decimal(one["tax_amount"]) == Decimal("180000")
    assert Decimal(one["invoice_value"]) == Decimal("1050000")
    assert one["tax_paid"] is True
    assert rest["items"][0]["tax_paid"] is False
    r = await client.get(f"{UPLOADS}/{uuid.uuid4()}/lines", headers=ws.headers())
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------- AC3: upload errors

ERRORS = [
    "tax_return_too_large",
    "tax_return_format",
    "tax_return_unreadable",
    "tax_return_kind_unknown",
    "tax_return_tax_id_unknown",
    "tax_return_tax_id_ambiguous",
]


@pytest.mark.parametrize("code", ERRORS, ids=ERRORS)
async def test_upload_errors(client: httpx.AsyncClient, ws: Workspace, code: str) -> None:
    await register(ws, GSTIN)
    kind, filename, data = KIND, "GSTR1.json", dump(example())
    if code == "tax_return_too_large":
        data = b" " * (5 * 1024 * 1024 + 1)
    elif code == "tax_return_format":
        data, filename = b"\xd0\xcf\x11\xe0" + b"\x00" * 64, "GSTR1_offline.xls"
    elif code == "tax_return_unreadable":
        data = b"this is not json"
    elif code == "tax_return_kind_unknown":
        kind = "XX_RETURN"
    elif code == "tax_return_tax_id_unknown":
        data = dump(gstr1(gstin=OTHER_GSTIN))
    else:
        other = await second_entity(client, ws)
        # The same number on a second entity (another country row, as the unique key allows).
        await register(ws, GSTIN, entity_id=other, country="AE")
    details = problem(
        await upload(client, ws.headers(), data, kind_code=kind, filename=filename), 422, code
    )
    if code == "tax_return_unreadable":
        assert details["reason"] == "unreadable"
    if code in ("tax_return_tax_id_unknown", "tax_return_tax_id_ambiguous"):
        assert details["tax_id"] in (GSTIN, OTHER_GSTIN)
    assert await footprint(ws) == (0, 0, 0)


async def test_unreadable_reasons(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    for data, reason in (
        (b"   ", "empty"),
        (dump({"gstin": GSTIN}), "not_gstr1"),
        (b"[" * 100_000 + b"]" * 100_000, "unreadable"),  # nesting too deep: no 500
    ):
        details = problem(await upload(client, ws.headers(), data), 422, "tax_return_unreadable")
        assert details["reason"] in (reason, "not_gstr1"), details
    assert await footprint(ws) == (0, 0, 0)


# ---------------------------------------------------------------- AC4: the check


async def test_check_end_to_end(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    a = await igst_claim(client, ws)
    b = await igst_claim(client, ws, issue_date="2026-11-10", sb_date="2026-11-12", igst="54000.00")
    # Not rows: a claim of another month, and a claim already received.
    october = await igst_claim(client, ws, issue_date="2026-10-30", sb_date="2026-11-02")
    received = await igst_claim(client, ws, issue_date="2026-11-20", sb_date="2026-11-21")
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            text("UPDATE incentive_claims SET status = 'received' WHERE id = :id"),
            {"id": received["claim"]["id"]},
        )
    body = gstr1(
        line_for(a),
        line_for(b, inum="EXP/26-27/14"),
        extra_line(),
        line_for(received),
    )
    made = ok(await upload(client, ws.headers(), dump(body)), 201)
    result = await check(client, ws.headers())
    assert (result["kind_code"], result["period"], result["tax_id"]) == (KIND, PERIOD, GSTIN)
    assert result["upload"]["id"] == made["id"]
    assert result["counts"] == {
        "matched": 1,
        "mismatch": 1,
        "missing_from_return": 0,
        "not_in_records": 2,  # the line with no shipping bill, and the received claim's line
    }
    statuses = [(r["status"], r["claim_id"]) for r in result["rows"]]
    assert statuses[0] == ("mismatch", b["claim"]["id"])
    assert statuses[-1] == ("matched", a["claim"]["id"])
    claim_ids = {r["claim_id"] for r in result["rows"]}
    assert october["claim"]["id"] not in claim_ids
    assert received["claim"]["id"] not in claim_ids
    mismatch = result["rows"][0]
    assert mismatch["declaration_id"] == b["sb"]["id"]
    assert mismatch["shipment_id"] == b["shipment"]["id"]
    assert mismatch["invoice_id"] == b["invoice"]["id"]
    assert mismatch["declaration_number"] == b["sb"]["number"]
    assert mismatch["invoice_number"] == b["invoice"]["ref"]
    assert mismatch["line"]["invoice_number"] == "EXP/26-27/14"
    assert mismatch["diffs"] == [
        {
            "field": "invoice_number",
            "return_value": "EXP/26-27/14",
            "our_value": b["invoice"]["ref"],
            "refund_error": "SB005",
            "fix": "Amend the invoice number in GSTR-1 Table 9A in your next return, or "
            "correct the invoice here if ours is wrong.",
        }
    ]
    extra = next(r for r in result["rows"] if r["declaration_number"] == "7809999")
    assert (extra["status"], extra["claim_id"], extra["diffs"]) == ("not_in_records", None, [])
    # October's claim is checked in October: missing, as nothing for it was uploaded there.
    ok(await upload(client, ws.headers(), dump(gstr1(fp="102026"))), 201)
    autumn = await check(client, ws.headers(), period="2026-10")
    assert [(r["status"], r["claim_id"]) for r in autumn["rows"]] == [
        ("missing_from_return", october["claim"]["id"])
    ]
    # Claims of another entity are not rows: its own return shows the same lines as not ours.
    other = await second_entity(client, ws)
    await register(ws, OTHER_GSTIN, entity_id=other)
    ok(await upload(client, ws.headers(), dump(gstr1(line_for(a), gstin=OTHER_GSTIN))), 201)
    theirs = await check(client, ws.headers(), entity_id=str(other))
    assert [(r["status"], r["claim_id"]) for r in theirs["rows"]] == [("not_in_records", None)]


async def test_check_without_upload(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    await igst_claim(client, ws)
    result = await check(client, ws.headers())
    assert (result["upload"], result["rows"], result["tax_id"]) == (None, [], None)
    assert result["counts"] == {
        "matched": 0,
        "mismatch": 0,
        "missing_from_return": 0,
        "not_in_records": 0,
    }
    r = await client.get(
        CHECKS, params={"kind_code": KIND, "period": "2026-13"}, headers=ws.headers()
    )
    assert r.status_code == 422, r.text
    r = await client.get(
        CHECKS, params={"kind_code": "XX_RETURN", "period": PERIOD}, headers=ws.headers()
    )
    problem(r, 422, "tax_return_kind_unknown")


async def test_check_uses_current_version(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    a = await igst_claim(client, ws)
    ok(await upload(client, ws.headers(), dump(gstr1(line_for(a, sbpcode="INMAA1")))), 201)
    first = await check(client, ws.headers())
    assert [(r["status"], [d["field"] for d in r["diffs"]]) for r in first["rows"]] == [
        ("mismatch", ["port_code"])
    ]
    v2 = ok(await upload(client, ws.headers(), dump(gstr1(line_for(a)))), 201)
    second = await check(client, ws.headers())
    assert second["upload"]["id"] == v2["id"]
    assert second["upload"]["version"] == 2
    assert [r["status"] for r in second["rows"]] == ["matched"]
    # IGST within ₹1 matches; the WOPAY report of an IGST-paid bill doesn't.
    ok(
        await upload(
            client,
            ws.headers(),
            dump(gstr1(line_for(a, itms=[{"txval": 1, "iamt": Decimal("180000.80")}]))),
        ),
        201,
    )
    assert [r["status"] for r in (await check(client, ws.headers()))["rows"]] == ["matched"]
    ok(await upload(client, ws.headers(), dump(gstr1(line_for(a), exp_typ="WOPAY"))), 201)
    [row] = (await check(client, ws.headers()))["rows"]
    assert [(d["field"], d["return_value"], d["our_value"]) for d in row["diffs"]] == [
        ("tax_paid", "false", "true")
    ]


# ---------------------------------------------------------------- AC5: isolation and scope


async def test_tenant_isolation(
    client: httpx.AsyncClient, ws: Workspace, make_workspace: WorkspaceFactory
) -> None:
    await register(ws, GSTIN)
    a = await igst_claim(client, ws)
    mine = ok(await upload(client, ws.headers(), dump(gstr1(line_for(a)))), 201)
    other = await make_workspace()
    assert ok(await client.get(UPLOADS, headers=other.headers()))["items"] == []
    r = await client.get(f"{UPLOADS}/{mine['id']}/lines", headers=other.headers())
    assert r.status_code == 404, r.text
    # Unregistered there: the same file is refused, nothing of A's is used.
    problem(
        await upload(client, other.headers(), dump(gstr1(line_for(a)))),
        422,
        "tax_return_tax_id_unknown",
    )
    # Registered there too: B's own upload, and B's check never shows A's claims.
    await register(other, GSTIN)
    theirs = ok(await upload(client, other.headers(), dump(gstr1(line_for(a)))), 201)
    assert theirs["version"] == 1
    assert theirs["id"] != mine["id"]
    result = await check(client, other.headers())
    assert [(r["status"], r["claim_id"]) for r in result["rows"]] == [("not_in_records", None)]
    assert result["upload"]["id"] == theirs["id"]
    mine_now = ok(await client.get(UPLOADS, headers=ws.headers()))
    assert [u["id"] for u in mine_now["items"]] == [mine["id"]]
    assert (await check(client, ws.headers()))["rows"][0]["claim_id"] == a["claim"]["id"]


async def test_entity_restricted_member_403(client: httpx.AsyncClient, ws: Workspace) -> None:
    default = await register(ws, GSTIN)
    other = await second_entity(client, ws)
    await register(ws, OTHER_GSTIN, entity_id=other)
    member, membership_id = await member_headers(client, ws, Role.FINANCE)
    ok(
        await client.put(
            f"{API}/workspace/members/{membership_id}/entities",
            json={"entity_ids": [str(other)]},
            headers=ws.headers(),
        )
    )
    r = await upload(client, member, dump(example()))
    assert r.status_code == 403, r.text
    assert await footprint(ws) == (0, 0, 0)
    r = await client.get(
        CHECKS,
        params={"kind_code": KIND, "period": PERIOD, "entity_id": str(default)},
        headers=member,
    )
    assert r.status_code == 403, r.text
    # Their own entity's return goes through, and they list only their entity's uploads.
    theirs = ok(await upload(client, member, dump(gstr1(gstin=OTHER_GSTIN))), 201)
    ok(await upload(client, ws.headers(), dump(example())), 201)
    listed = ok(await client.get(UPLOADS, headers=member))
    assert [u["id"] for u in listed["items"]] == [theirs["id"]]


# ---------------------------------------------------------------- AC6: permissions


async def test_permissions(client: httpx.AsyncClient, ws: Workspace) -> None:
    await register(ws, GSTIN)
    made = ok(await upload(client, ws.headers(), dump(example())), 201)
    sales = await ws.add_member(Role.SALES)  # no finance:read
    admin = await ws.add_member(Role.ADMIN)  # finance:read, no finance:write
    lines = f"{UPLOADS}/{made['id']}/lines"
    params = {"kind_code": KIND, "period": PERIOD}
    assert (await upload(client, sales, dump(example()))).status_code == 403
    assert (await client.get(UPLOADS, headers=sales)).status_code == 403
    assert (await client.get(lines, headers=sales)).status_code == 403
    assert (await client.get(CHECKS, params=params, headers=sales)).status_code == 403
    changed = example()
    del changed["exp"][0]["inv"][0]
    assert (await upload(client, admin, dump(changed))).status_code == 403
    assert (await client.get(UPLOADS, headers=admin)).status_code == 200
    assert (await client.get(lines, headers=admin)).status_code == 200
    assert (await client.get(CHECKS, params=params, headers=admin)).status_code == 200
    finance = await ws.add_member(Role.FINANCE)
    assert ok(await upload(client, finance, dump(changed)), 201)["version"] == 2
