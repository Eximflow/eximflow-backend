"""The public share page end to end (#222, POR-01, ADR 0391 "Public view"): no sign-in, the token
the only credential; counted views and private headers; every token state; the documents a link
shows; nothing beyond the link's limits in the payload; downloads and their audit row; the per-IP
limit; and tenant isolation. Synthetic data only."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text, update

from app.api import ratelimits
from app.api.deps.base import get_object_storage
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.config import get_settings
from app.core.share_tokens import parse
from app.db.session import tenant_session
from app.models.document import Document
from app.models.shipment import Booking, Container, Milestone
from app.models.tenant import Tenant
from tests.integration.conftest import Workspace
from tests.integration.payments.money_support import ctx
from tests.integration.payments.support import API, ok, party

LINKS = f"{API}/share-links"
PUBLIC = f"{API}/public/shares"
PRIVATE = {
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-robots-tag": "noindex",
}
INTERNAL_NOTE = "Internal note: margin is thin, do not tell the buyer"
UPLOADED_NAME = "anna-desktop-final-FINAL-v3.pdf"


@pytest.fixture(autouse=True)
def fake_storage(app: FastAPI) -> FakeStorage:
    storage = FakeStorage()
    app.dependency_overrides[get_object_storage] = lambda: storage
    return storage


# ---------------------------------------------------------------- builders


async def a_shipment(client: httpx.AsyncClient, ws: Workspace) -> str:
    customer = await party(client, ws, "Rhein Chemie Synthetic GmbH", ["customer"])
    r = await client.post(
        f"{API}/shipments",
        json={
            "customer_id": customer,
            "destination_country": "DE",
            "origin_country": "IN",
            "pol": "INNSA",
            "pod": "DEHAM",
            "incoterm": "FOB",
            "incoterm_place": "Nhava Sheva",
            "payment_method": "open_account",
            "notes": INTERNAL_NOTE,
        },
        headers=ws.headers(),
    )
    return str(ok(r, 201)["id"])


async def sql(ws: Workspace, statement: str, **params: Any) -> list[Any]:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        result = await s.execute(text(statement), params)
        return list(result.all()) if statement.lstrip().upper().startswith("SELECT") else []


async def a_document(
    ws: Workspace,
    shipment_id: str,
    type_code: str = "BL",
    *,
    final: bool = True,
    lineage: uuid.UUID | None = None,
    version: int = 1,
    number: str | None = None,
) -> str:
    content = uuid.uuid4().bytes
    doc = Document(
        tenant_id=ws.tenant_id,
        lineage_id=lineage or uuid.uuid4(),
        version=version,
        is_current=True,
        document_type_code=type_code,
        source="received",
        status="approved",
        shipment_id=uuid.UUID(shipment_id),
        storage_key=f"synthetic/{uuid.uuid4().hex}.pdf",
        sha256=hashlib.sha256(content).hexdigest(),
        mime_type="application/pdf",
        size_bytes=81234,
        original_filename=UPLOADED_NAME,
        doc_number=number,
        issued_on=date(2026, 12, 1),
        page_count=2,
        locked_at=clock.now() if final else None,
    )
    async with tenant_session(ctx(ws), ws.sessions) as s:
        if lineage is not None:
            # One current version per lineage: the new one takes over.
            await s.execute(
                text("UPDATE documents SET is_current = false WHERE lineage_id = :l"),
                {"l": lineage},
            )
        s.add(doc)
        await s.flush()
        return str(doc.id)


async def logistics(client: httpx.AsyncClient, ws: Workspace, shipment_id: str) -> None:
    """A current booking with a carrier, a container and a sailed milestone; a cargo value."""
    carrier = await party(client, ws, "Synthetic Ocean Line", ["shipping_line"])
    ship = uuid.UUID(shipment_id)
    sailed = datetime(2026, 12, 5, 6, 0, tzinfo=clock.now().tzinfo)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            Booking(
                tenant_id=ws.tenant_id,
                shipment_id=ship,
                carrier_id=uuid.UUID(carrier),
                vessel_name="MSC SYNTHETIA",
                voyage_no="FE449W",
                is_current=True,
            )
        )
        s.add(
            Container(
                tenant_id=ws.tenant_id,
                shipment_id=ship,
                container_number="MSCU1234565",
                size_type="22G1",
                seal_numbers=["SL778812"],
            )
        )
        s.add(
            Milestone(
                tenant_id=ws.tenant_id,
                shipment_id=ship,
                code="SAILED",
                actual_at=sailed,
                location="INNSA",
            )
        )
        await s.execute(
            text(
                "UPDATE shipments SET value_amount = 41250.5, value_currency = 'USD' WHERE id = :id"
            ),
            {"id": ship},
        )


def link_body(shipment_id: str, **kw: Any) -> dict[str, Any]:
    return {
        "subject_type": "shipment",
        "shipment_id": shipment_id,
        "recipient_name": "Rahul (Seaways CHA)",
        "recipient_email": "rahul@seaways.example",
        "allow_download": False,
        "show_commercial": False,
        "expires_at": (clock.now() + timedelta(days=13)).isoformat(),
        **kw,
    }


async def a_link(
    client: httpx.AsyncClient, ws: Workspace, shipment_id: str, **kw: Any
) -> dict[str, Any]:
    r = await client.post(LINKS, json=link_body(shipment_id, **kw), headers=ws.headers())
    return ok(r, 201)


def problem(r: httpx.Response, status: int, code: str) -> None:
    assert r.status_code == status, r.text
    assert r.json()["details"]["code"] == code, r.text
    assert_no_secret(r)


def assert_no_secret(r: httpx.Response) -> None:
    """No `shl_<key_id>.<secret>` in the body: the path in `instance` is redacted."""
    path = r.request.url.path
    if "/public/shares/shl_" in path:
        secret = path.split("/public/shares/", 1)[1].split("/", 1)[0].split(".", 1)[-1]
        assert secret not in r.text, r.text


def assert_private(r: httpx.Response) -> None:
    for name, value in PRIVATE.items():
        assert r.headers.get(name) == value, (name, dict(r.headers))


async def views(ws: Workspace, link_id: str) -> tuple[int, datetime | None]:
    [row] = await sql(
        ws,
        "SELECT view_count, last_viewed_at FROM share_links WHERE id = :id",
        id=uuid.UUID(link_id),
    )
    return int(row[0]), row[1]


async def downloads(ws: Workspace, shipment_id: str) -> list[dict[str, Any]]:
    rows = await sql(
        ws,
        "SELECT changes, actor_type, actor_id FROM audit_log WHERE subject_type = 'shipment'"
        " AND subject_id = :id AND action = 'share_link.downloaded'",
        id=uuid.UUID(shipment_id),
    )
    return [{"changes": r[0], "actor_type": r[1], "actor_id": r[2]} for r in rows]


def download_url(token: str, document_id: str) -> str:
    return f"{PUBLIC}/{token}/documents/{document_id}/download"


# ---------------------------------------------------------------- AC1


async def test_ac1_view_counts_and_headers(client: httpx.AsyncClient, ws: Workspace) -> None:
    ship = await a_shipment(client, ws)
    await logistics(client, ws, ship)
    link = await a_link(client, ws, ship, note="Docs for the CHA")
    bl = await a_document(ws, ship, "BL", number="BL-26-0418")
    assert await views(ws, link["id"]) == (0, None)

    # No Authorization header at all.
    r = await client.get(f"{PUBLIC}/{link['token']}")
    assert r.status_code == 200, r.text
    assert_private(r)
    body = r.json()
    assert set(body) == {"workspace", "link", "shipment", "documents"}
    [name, country] = (
        await sql(ws, "SELECT name, country FROM tenants WHERE id = :id", id=ws.tenant_id)
    )[0]
    assert body["workspace"] == {"name": name, "country": country, "logo_url": None}
    assert body["link"] == {
        "subject_type": "shipment",
        "recipient_name": "Rahul (Seaways CHA)",
        "expires_at": body["link"]["expires_at"],
        "allow_download": False,
        "note": "Docs for the CHA",
    }
    sh = body["shipment"]
    assert sh["ref"] == link["shipment_ref"]
    assert sh["mode"] == "sea"
    assert sh["origin"]["code"] == "INNSA"
    assert sh["origin"]["country"] == "IN"
    assert sh["origin"]["name"]
    assert sh["destination"]["code"] == "DEHAM"
    assert sh["destination"]["country"] == "DE"
    assert sh["carrier"].startswith("Synthetic Ocean Line")
    assert (sh["vessel"], sh["voyage"]) == ("MSC SYNTHETIA", "FE449W")
    assert sh["atd"] is not None
    assert sh["ata"] is None
    assert [c["no"] for c in sh["containers"]] == ["MSCU1234565"]
    assert sh["containers"][0]["seal"] == "SL778812"
    assert sh["containers"][0]["type"]
    assert [m["code"] for m in sh["milestones"]] == ["SAILED"]
    assert sh["milestones"][0]["location"] == "INNSA"
    assert sh["invoice_value"] is None
    assert [d["id"] for d in body["documents"]] == [bl]
    assert body["documents"][0] == {
        "id": bl,
        "type_label": body["documents"][0]["type_label"],
        "number": "BL-26-0418",
        "category": "transport",
        "issued_on": "2026-12-01",
        "pages": 2,
        "size_bytes": 81234,
    }

    count, seen = await views(ws, link["id"])
    assert count == 1
    assert seen is not None
    assert (await client.get(f"{PUBLIC}/{link['token']}")).status_code == 200
    assert (await views(ws, link["id"]))[0] == 2
    # The workspace's own read of the link shows the count.
    read = ok(await client.get(f"{LINKS}/{link['id']}", headers=ws.headers()))
    assert read["view_count"] == 2
    assert read["last_viewed_at"] is not None


# ---------------------------------------------------------------- AC2


async def test_ac2_token_states(client: httpx.AsyncClient, ws: Workspace) -> None:
    ship = await a_shipment(client, ws)
    link = await a_link(client, ws, ship)
    token = link["token"]
    parsed = parse(token)
    assert parsed is not None
    doc = await a_document(ws, ship)

    # Malformed, unknown key id, wrong secret: one 404, private headers, nothing counted.
    wrong_secret = f"shl_{parsed.key_id}.{'A' * 43}"
    unknown_key = f"shl_{'a' * 16}.{token.split('.', 1)[1]}"
    for bad in ("garbage", token[:-1], unknown_key, wrong_secret):
        r = await client.get(f"{PUBLIC}/{bad}")
        problem(r, 404, "share_not_found")
        assert_private(r)
        problem(await client.get(download_url(bad, doc)), 404, "share_not_found")
    assert (await views(ws, link["id"]))[0] == 0
    # The 404s for a wrong secret and an unknown key id read the same.
    a = (await client.get(f"{PUBLIC}/{wrong_secret}")).json()
    b = (await client.get(f"{PUBLIC}/{unknown_key}")).json()
    assert {k: v for k, v in a.items() if k not in {"instance", "traceId"}} == {
        k: v for k, v in b.items() if k not in {"instance", "traceId"}
    }

    # Pending approval: 404 even with the right secret.
    await sql(
        ws, "UPDATE share_links SET approved = false WHERE id = :id", id=uuid.UUID(link["id"])
    )
    problem(await client.get(f"{PUBLIC}/{token}"), 404, "share_not_found")
    await sql(ws, "UPDATE share_links SET approved = true WHERE id = :id", id=uuid.UUID(link["id"]))
    assert (await client.get(f"{PUBLIC}/{token}")).status_code == 200

    # Expired: 410 with the right secret, 404 with a wrong one.
    await sql(
        ws,
        "UPDATE share_links SET expires_at = now() - interval '1 minute' WHERE id = :id",
        id=uuid.UUID(link["id"]),
    )
    r = await client.get(f"{PUBLIC}/{token}")
    problem(r, 410, "share_expired")
    assert_private(r)
    problem(await client.get(download_url(token, doc)), 410, "share_expired")
    problem(await client.get(f"{PUBLIC}/{wrong_secret}"), 404, "share_not_found")

    # Revoked: 410 `share_revoked` (revoked wins over expired); 404 with a wrong secret.
    other = await a_link(client, ws, ship)
    assert (await client.delete(f"{LINKS}/{other['id']}", headers=ws.headers())).status_code == 204
    problem(await client.get(f"{PUBLIC}/{other['token']}"), 410, "share_revoked")
    await sql(
        ws, "UPDATE share_links SET revoked_at = now() WHERE id = :id", id=uuid.UUID(link["id"])
    )
    problem(await client.get(f"{PUBLIC}/{token}"), 410, "share_revoked")
    other_parsed = parse(other["token"])
    assert other_parsed is not None
    problem(
        await client.get(f"{PUBLIC}/shl_{other_parsed.key_id}.{'B' * 43}"), 404, "share_not_found"
    )
    # Only the one successful view above was counted.
    assert (await views(ws, link["id"]))[0] == 1
    assert (await views(ws, other["id"]))[0] == 0


# ---------------------------------------------------------------- AC3


async def test_ac3_document_sets(client: httpx.AsyncClient, ws: Workspace) -> None:
    ship = await a_shipment(client, ws)
    bl = await a_document(ws, ship, "BL")
    coo = await a_document(ws, ship, "COO")
    ci = await a_document(ws, ship, "CI")
    phyto = await a_document(ws, ship, "PHYTO")
    plain = await a_link(client, ws, ship, subject_type="document_set", document_ids=[coo, bl, ci])
    commercial = await a_link(
        client,
        ws,
        ship,
        subject_type="document_set",
        document_ids=[coo, bl, ci],
        show_commercial=True,
    )

    def ids(r: httpx.Response) -> list[str]:
        return [d["id"] for d in ok(r)["documents"]]

    # Exactly the chosen documents (never the unchosen phyto), commercial ones only when shown.
    assert ids(await client.get(f"{PUBLIC}/{plain['token']}")) == [coo, bl]
    assert ids(await client.get(f"{PUBLIC}/{commercial['token']}")) == [coo, bl, ci]
    # A chosen document that is no longer final, or archived, drops out.
    await sql(ws, "UPDATE documents SET locked_at = NULL WHERE id = :id", id=uuid.UUID(bl))
    await sql(ws, "UPDATE documents SET archived_at = now() WHERE id = :id", id=uuid.UUID(coo))
    assert ids(await client.get(f"{PUBLIC}/{commercial['token']}")) == [ci]
    assert phyto not in ids(await client.get(f"{PUBLIC}/{commercial['token']}"))

    # A whole-shipment link: the shipment's final documents at view time, latest final version
    # per lineage, drafts and internal documents never.
    whole = await a_link(client, ws, ship)
    lineage = uuid.uuid4()
    v1 = await a_document(ws, ship, "INSP", lineage=lineage, version=1)
    assert v1 in ids(await client.get(f"{PUBLIC}/{whole['token']}"))
    v2 = await a_document(ws, ship, "INSP", lineage=lineage, version=2)
    await a_document(ws, ship, "INSP", lineage=lineage, version=3, final=False)
    draft = await a_document(ws, ship, "FUMIG", final=False)
    internal = await a_document(ws, ship, "OTHER")
    shown = ids(await client.get(f"{PUBLIC}/{whole['token']}"))
    assert v2 in shown
    assert v1 not in shown
    assert draft not in shown
    assert internal not in shown
    assert ci not in shown  # commercial, and the link doesn't show commercial values
    assert phyto in shown
    assert set(shown) == {v2, phyto}


# ---------------------------------------------------------------- AC4


async def test_ac4_no_leaks(client: httpx.AsyncClient, ws: Workspace) -> None:
    ship = await a_shipment(client, ws)
    await logistics(client, ws, ship)
    plain = await a_link(client, ws, ship)
    commercial = await a_link(client, ws, ship, show_commercial=True)

    r = await client.get(f"{PUBLIC}/{plain['token']}")
    assert ok(r)["shipment"]["invoice_value"] is None
    shown = ok(await client.get(f"{PUBLIC}/{commercial['token']}"))["shipment"]["invoice_value"]
    assert shown is not None
    assert (Decimal(shown["amount"]), shown["currency"]) == (Decimal("41250.5"), "USD")

    owner_email = (await sql(ws, "SELECT email FROM users WHERE id = :id", id=ws.owner_id))[0][0]
    contacts = [
        str(row[0]) for row in await sql(ws, "SELECT email FROM contacts WHERE email IS NOT NULL")
    ]
    customer = (
        await sql(
            ws,
            "SELECT p.legal_name FROM parties p JOIN shipments s ON s.customer_id = p.id"
            " WHERE s.id = :id",
            id=uuid.UUID(ship),
        )
    )[0][0]
    for raw in (r.text, (await client.get(f"{PUBLIC}/{commercial['token']}")).text):
        lowered = raw.lower()
        assert "@" not in raw  # no email of any kind: users, contacts, the recipient's
        for secret in (
            owner_email,
            "rahul@seaways.example",
            INTERNAL_NOTE,
            customer,
            str(ws.tenant_id),
            str(ws.owner_id),
            plain["token"],
            commercial["token"],
            *contacts,
        ):
            assert str(secret) not in raw, secret
        for field in ("iban", "swift", "bank", "account_number", "notes", "secret_hash", "key_id"):
            assert field not in lowered, field


# ---------------------------------------------------------------- AC5


async def test_ac5_download_rules(client: httpx.AsyncClient, ws: Workspace) -> None:
    ship = await a_shipment(client, ws)
    bl = await a_document(ws, ship, "BL", number="BL-26-0418")
    ci = await a_document(ws, ship, "CI")
    pl = await a_document(ws, ship, "PL", number="PL-26-0418")
    no_download = await a_link(client, ws, ship)
    can = await a_link(client, ws, ship, allow_download=True)

    r = await client.get(download_url(no_download["token"], bl))
    problem(r, 403, "download_not_allowed")
    assert_private(r)

    before = clock.now()
    r = await client.get(download_url(can["token"], bl))
    assert r.status_code == 200, r.text
    assert_private(r)
    signed = r.json()
    assert set(signed) == {"url", "expires_at"}
    assert signed["url"].startswith("fake://")
    expires = datetime.fromisoformat(signed["expires_at"])
    assert expires <= clock.now() + timedelta(minutes=5)
    assert expires > before
    assert "expires=" in signed["url"]
    assert int(signed["url"].split("expires=", 1)[1].split("&", 1)[0]) <= 300

    # Named from the type and number, never the uploader's file name.
    disposition = unquote(signed["url"].split("&download=", 1)[1])
    assert 'filename="BL-BL-26-0418.pdf"' in disposition
    assert UPLOADED_NAME not in unquote(signed["url"])

    [row] = await downloads(ws, ship)
    assert row["changes"] == {"document_id": bl, "share_link_id": can["id"]}
    assert row["actor_type"] == "system"
    assert row["actor_id"] is None
    # Downloads aren't views.
    assert (await views(ws, can["id"]))[0] == 0

    # A commercial document isn't shown without commercial values, so it can't be downloaded;
    # nor can a draft, an unknown id or a malformed one.
    draft = await a_document(ws, ship, "COO", final=False)
    for missing in (ci, draft, str(uuid.uuid4()), "not-a-uuid"):
        r = await client.get(download_url(can["token"], missing))
        problem(r, 404, "document_not_shared")
    assert len(await downloads(ws, ship)) == 1

    # The packing list: on a plain link (no commercial values) it is listed and downloads.
    listed = ok(await client.get(f"{PUBLIC}/{can['token']}"))["documents"]
    assert {d["id"] for d in listed} == {bl, pl}
    [pl_row] = [d for d in listed if d["id"] == pl]
    assert (pl_row["type_label"], pl_row["category"]) == ("Packing list", "commercial")
    r = await client.get(download_url(can["token"], pl))
    assert r.status_code == 200, r.text
    assert 'filename="PL-PL-26-0418.pdf"' in unquote(r.json()["url"])
    assert len(await downloads(ws, ship)) == 2


# ---------------------------------------------------------------- AC6


async def test_ac6_rate_limit(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = get_settings()
    monkeypatch.setattr(
        ratelimits, "get_settings", lambda: real.model_copy(update={"http_rate_limits": True})
    )
    limiter = MemoryRateLimiter()
    app.dependency_overrides[ratelimits.get_request_rate_limiter] = lambda: limiter
    ship = await a_shipment(client, ws)
    link = await a_link(client, ws, ship)
    limit = ratelimits.PUBLIC_SHARE_REQUESTS_PER_MINUTE
    # Keep requests in one fixed window even if the runner crosses a minute boundary.
    with clock.frozen_at(clock.now()):
        # Misses count too: guessing looks like them.
        for i in range(limit):
            target = link["token"] if i % 2 else "garbage"
            assert (await client.get(f"{PUBLIC}/{target}")).status_code in (200, 404)
        r = await client.get(f"{PUBLIC}/{link['token']}")
        assert r.status_code == 429, r.text
        assert link["token"].split(".", 1)[1] not in r.text
        assert int(r.headers["Retry-After"]) >= 1
        assert_private(r)
    # The refused view wasn't counted.
    assert (await views(ws, link["id"]))[0] == limit // 2
    # Another address is not throttled.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 5000)),
        base_url="http://test",
    ) as other:
        assert (await other.get(f"{PUBLIC}/{link['token']}")).status_code == 200


# ---------------------------------------------------------------- AC7


async def test_ac7_isolation(client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace) -> None:
    mine = await a_shipment(client, ws)
    mine_too = await a_shipment(client, ws)
    theirs = await a_shipment(client, other_ws)
    my_doc = await a_document(ws, mine, "BL")
    my_other_shipment_doc = await a_document(ws, mine_too, "BL")
    their_doc = await a_document(other_ws, theirs, "BL")
    my_link = await a_link(client, ws, mine, allow_download=True)
    their_link = await a_link(client, other_ws, theirs, allow_download=True)

    mine_view = ok(await client.get(f"{PUBLIC}/{my_link['token']}"))
    their_view = ok(await client.get(f"{PUBLIC}/{their_link['token']}"))
    assert [d["id"] for d in mine_view["documents"]] == [my_doc]
    assert [d["id"] for d in their_view["documents"]] == [their_doc]
    assert mine_view["workspace"]["name"] != their_view["workspace"]["name"]
    assert their_view["shipment"]["ref"] == their_link["shipment_ref"]
    assert my_doc not in str(their_view)
    # Another tenant's document, or another shipment's in the same tenant: 404, no audit row.
    for foreign in (their_doc, my_other_shipment_doc):
        problem(
            await client.get(download_url(my_link["token"], foreign)), 404, "document_not_shared"
        )
    problem(await client.get(download_url(their_link["token"], my_doc)), 404, "document_not_shared")
    assert await downloads(ws, mine) == []
    assert await downloads(other_ws, theirs) == []

    # One workspace's key id with another link's secret matches nothing.
    my_key = parse(my_link["token"])
    assert my_key is not None
    forged = f"shl_{my_key.key_id}.{their_link['token'].split('.', 1)[1]}"
    problem(await client.get(f"{PUBLIC}/{forged}"), 404, "share_not_found")

    # The views were counted on each tenant's own link only.
    assert (await views(ws, my_link["id"]))[0] == 1
    assert (await views(other_ws, their_link["id"]))[0] == 1


# ---------------------------------------------------------------- closed workspaces


async def test_suspended_or_deleted_workspace_is_404(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    ship = await a_shipment(client, ws)
    link = await a_link(client, ws, ship, allow_download=True)
    doc = await a_document(ws, ship, "BL")
    assert (await client.get(f"{PUBLIC}/{link['token']}")).status_code == 200
    unknown = (await client.get(f"{PUBLIC}/shl_{'a' * 16}.{'C' * 43}")).json()

    def same(body: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in body.items() if k not in {"instance", "traceId"}}

    for state in ("suspended", "deleted"):
        async with tenant_session(ctx(ws), ws.sessions) as s:
            await s.execute(update(Tenant).where(Tenant.id == ws.tenant_id).values(status=state))
        r = await client.get(f"{PUBLIC}/{link['token']}")
        problem(r, 404, "share_not_found")
        assert_private(r)
        assert same(r.json()) == same(unknown)
        problem(await client.get(download_url(link["token"], doc)), 404, "share_not_found")
    assert (await views(ws, link["id"]))[0] == 1
    assert await downloads(ws, ship) == []
