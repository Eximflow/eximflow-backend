"""List exports end to end: permission and validation, the background job (CSV and XLSX content,
large row counts streamed in batches), signed download, history, isolation and expiry."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from openpyxl import load_workbook
from sqlalchemy import text

from app.api.deps import base as deps_base  # #799: patch where the provider reads it
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from app.core.record_constants import EXPORT_TASK, ExportResource
from app.db.session import tenant_session
from app.repositories.export import ExportQuery, ExportRepository, export_scope
from app.repositories.unit_of_work import UnitOfWork
from app.services.export_service import ExportJobs, ExportSettings
from app.services.record_timers import handle_export_expire
from app.services.timer_handlers import TimerJob
from tests.integration.conftest import Workspace
from tests.integration.records.conftest import API, ctx_for, ok, party, rows
from tests.integration.shipments.conftest import make_shipment

pytestmark = pytest.mark.asyncio
URL = f"{API}/exports"
SETTINGS = ExportSettings(
    max_rows=5000, ttl=timedelta(days=7), signed_url_ttl=timedelta(minutes=15), batch_size=100
)


async def _run(ws: Workspace, storage: FakeStorage, export_id: str) -> str:
    jobs = ExportJobs(export_scope(ws.sessions), storage, SETTINGS)
    return await jobs.run(ctx_for(ws), uuid.UUID(export_id))


async def _content(storage: FakeStorage, ws: Workspace, export_id: str, fmt: str) -> bytes:
    return await storage.get(ctx_for(ws), f"exports/{export_id}.{fmt}")


async def test_csv_export_of_parties_end_to_end(
    client: httpx.AsyncClient, ws: Workspace, queue: FakeTaskQueue, storage: FakeStorage
) -> None:
    await party(client, ws, "=HYPERLINK Synthetic Ltd", country="IN")
    await party(client, ws, "Alpha Synthetic GmbH")
    job = await ok(
        await client.post(
            URL,
            json={"resource": "parties", "columns": ["legal_name", "country", "is_active"]},
            headers=ws.headers(),
        ),
        202,
    )
    assert job["status"] == "queued"
    assert job["resource_label"] == "Parties"
    # Started only after the request committed.
    [task] = [t for t in queue.enqueued if t.task == EXPORT_TASK]
    assert task.payload == {"export_id": job["id"]}
    assert task.ctx.tenant_id == ws.tenant_id
    assert await _run(ws, storage, job["id"]) == "ready"
    assert await _run(ws, storage, job["id"]) == "ready"  # a repeated delivery does nothing
    got = await ok(await client.get(f"{URL}/{job['id']}", headers=ws.headers()))
    assert got["status"] == "ready"
    assert got["row_count"] == 2
    assert got["download_url"]
    assert got["file_name"].startswith("parties-")
    data = (await _content(storage, ws, job["id"], "csv")).decode("utf-8-sig")
    lines = list(csv.reader(io.StringIO(data)))
    assert lines[0] == ["Legal name", "Country", "Active"]
    assert ["Alpha Synthetic GmbH", "DE", "Yes"] in lines
    assert ["'=HYPERLINK Synthetic Ltd", "IN", "Yes"] in lines
    history = await ok(await client.get(URL, headers=ws.headers()))
    assert [e["id"] for e in history["items"]] == [job["id"]]
    # The background job tells the requester it's ready.
    mine = await ok(await client.get(f"{API}/notifications", headers=ws.headers()))
    assert [(n["kind"], n["body"]) for n in mine["items"]] == [("export_ready", "Parties: 2 rows")]


async def test_xlsx_export_with_filters(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    await party(client, ws, "Kerala Synthetic Spices", country="IN", roles=["supplier"])
    await party(client, ws, "Hamburg Synthetic Buyer", country="DE", roles=["customer"])
    job = await ok(
        await client.post(
            URL,
            json={"resource": "parties", "format": "xlsx", "filters": {"country": "IN"}},
            headers=ws.headers(),
        ),
        202,
    )
    assert job["columns"][0] == "legal_name"
    await _run(ws, storage, job["id"])
    book = load_workbook(io.BytesIO(await _content(storage, ws, job["id"], "xlsx")))
    values = [list(r) for r in book.active.iter_rows(values_only=True)]  # type: ignore[union-attr]
    assert values[0][0] == "Legal name"
    assert [v[0] for v in values[1:]] == ["Kerala Synthetic Spices"]


async def test_large_exports_stream_in_batches(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    n = 1250
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        await s.execute(
            text(
                "INSERT INTO parties (id, tenant_id, legal_name, roles, country, tax_ids,"
                " email_domains, is_active, version)"
                " SELECT gen_random_uuid(), :t, 'Bulk Synthetic ' || lpad(i::text, 5, '0'),"
                " ARRAY['customer'], 'DE', '[]'::jsonb, ARRAY[]::varchar[], true, 1"
                " FROM generate_series(1, :n) AS i"
            ),
            {"t": ws.tenant_id, "n": n},
        )
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        batches = [
            len(b)
            async for b in ExportRepository(s).stream(
                ExportResource.PARTIES, ExportQuery(), max_rows=10_000, batch=500
            )
        ]
    assert batches == [500, 500, 250]
    job = await ok(await client.post(URL, json={"resource": "parties"}, headers=ws.headers()), 202)
    await _run(ws, storage, job["id"])
    got = await ok(await client.get(f"{URL}/{job['id']}", headers=ws.headers()))
    assert got["row_count"] == n
    data = (await _content(storage, ws, job["id"], "csv")).decode("utf-8-sig")
    assert len(data.strip().splitlines()) == n + 1


async def test_row_limit_columns_filters_and_permissions(
    client: httpx.AsyncClient, ws: Workspace, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(3):
        await party(client, ws)
    r = await client.post(
        URL, json={"resource": "parties", "columns": ["cost_total"]}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["unknown"] == ["cost_total"]
    r = await client.post(
        URL, json={"resource": "parties", "filters": {"is_dg": True}}, headers=ws.headers()
    )
    assert r.status_code == 422
    monkeypatch.setattr(
        deps_base,
        "export_settings",
        lambda _s: SETTINGS.__class__(2, SETTINGS.ttl, SETTINGS.signed_url_ttl),
    )
    r = await client.post(URL, json={"resource": "parties"}, headers=ws.headers())
    assert r.status_code == 422
    assert r.json()["details"] == {"code": "too_many_rows", "rows": 3, "limit": 2}
    ops = await ws.add_member(Role.OPS)
    assert (await client.post(URL, json={"resource": "invoices"}, headers=ops)).status_code == 403
    resources = await ok(await client.get(f"{URL}/resources", headers=ops))
    assert "invoices" not in {x["resource"] for x in resources}
    assert "shipments" in {x["resource"] for x in resources}


async def test_exports_are_private_to_their_requester_and_workspace(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    ops = await ws.add_member(Role.OPS)
    job = await ok(await client.post(URL, json={"resource": "products"}, headers=ops), 202)
    await _run(ws, storage, job["id"])
    other_ops = await ws.add_member(Role.OPS)
    assert (await client.get(f"{URL}/{job['id']}", headers=other_ops)).status_code == 404
    assert (await client.get(f"{URL}/{job['id']}", headers=other_ws.headers())).status_code == 404
    # Admins (owner) may look; the requester was told it is ready.
    assert (await client.get(f"{URL}/{job['id']}", headers=ws.headers())).status_code == 200
    notices = await ok(await client.get(f"{API}/notifications", headers=ops))
    assert [(n["kind"], n["body"]) for n in notices["items"]] == [
        ("export_ready", "Products: 0 rows")
    ]


async def test_expiry_deletes_the_file_and_keeps_history(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await ok(await client.post(URL, json={"resource": "parties"}, headers=ws.headers()), 202)
    await _run(ws, storage, job["id"])
    timers = await rows(
        ws, "SELECT kind FROM timers WHERE subject_id = :id", id=uuid.UUID(job["id"])
    )
    assert [t[0] for t in timers] == ["export.expire"]
    from app.services import record_timers

    monkeypatch.setattr(record_timers, "get_storage", lambda: storage)
    expire = TimerJob(
        id=uuid.uuid4(),
        kind="export.expire",
        subject_type="export",
        subject_id=uuid.UUID(job["id"]),
        due_at=job_time(job),
    )
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        await handle_export_expire(ctx_for(ws), UnitOfWork(s), expire)
    got = await ok(await client.get(f"{URL}/{job['id']}", headers=ws.headers()))
    assert got["status"] == "expired"
    assert got["download_url"] is None
    assert await storage.list_keys(ctx_for(ws), "exports/") == []


def job_time(job: dict[str, Any]) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(job["created_at"])


async def test_a_failed_job_is_marked_and_the_requester_can_retry(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    class Broken(FakeStorage):
        async def put(self, *_: Any, **__: Any) -> None:
            raise OSError("disk full")

    job = await ok(await client.post(URL, json={"resource": "parties"}, headers=ws.headers()), 202)
    with pytest.raises(OSError, match="disk full"):
        await ExportJobs(export_scope(ws.sessions), Broken(), SETTINGS).run(
            ctx_for(ws), uuid.UUID(job["id"])
        )
    got = await ok(await client.get(f"{URL}/{job['id']}", headers=ws.headers()))
    assert got["status"] == "failed"
    assert got["error"] == "The export couldn't be created. Try again."


async def test_shipment_register_xlsx_preserves_display_columns(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    from tests.integration.shipments.conftest import add_line

    shipment = await make_shipment(client, ws, owner_user_id=str(ws.owner_id))
    await add_line(client, ws, shipment["id"])
    columns = ["ref", "customer", "route", "risk", "etd", "eta", "value", "owner"]
    request = {"resource": "shipments", "format": "xlsx", "columns": columns}
    job = await ok(await client.post(URL, json=request, headers=ws.headers()), 202)
    await _run(ws, storage, job["id"])
    book = load_workbook(io.BytesIO(await _content(storage, ws, job["id"], "xlsx")))
    assert book.active is not None
    header, row = list(book.active.values)
    assert header == ("Number", "Customer", "Route", "Risk", "ETD", "ETA", "Value", "Owner")
    assert row[0] == shipment["ref"]
    assert row[1]
    assert row[2:4] == ("INNSA → DEHAM", shipment["risk_level"])
    assert row[6:] == ("USD 45000.5000", "Synthetic Owner")
    viewer = await ws.add_member(Role.VIEWER)
    for key in ("value", "value_amount", "value_currency"):
        response = await client.post(URL, json={**request, "columns": [key]}, headers=viewer)
        assert response.status_code == 403


async def test_shipment_register_and_export_share_destination_and_etd(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    expected = await make_shipment(client, ws, etd="2026-12-31T23:59:59Z")
    await make_shipment(client, ws, etd="2027-01-01T00:00:00Z")
    await make_shipment(client, ws, etd="2026-11-30T23:59:59Z")
    await make_shipment(client, ws, destination_country="US", etd="2026-12-25T00:00:00Z")
    filters: dict[str, Any] = {
        "destination_country": ["DE", "NL"],
        "etd_from": "2026-12-01",
        "etd_to": "2026-12-31",
    }
    listing = await ok(await client.get(f"{API}/shipments", params=filters, headers=ws.headers()))
    assert [item["ref"] for item in listing["items"]] == [expected["ref"]]
    request = {"resource": "shipments", "columns": ["ref"], "filters": filters, "format": "xlsx"}
    job = await ok(await client.post(URL, json=request, headers=ws.headers()), 202)
    await _run(ws, storage, job["id"])
    book = load_workbook(io.BytesIO(await _content(storage, ws, job["id"], "xlsx")))
    assert book.active is not None
    assert list(book.active.values) == [("Number",), (expected["ref"],)]


async def test_shipment_export_carries_the_status_tracks(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    """ADR 0071: the shipment list export shows the status, phase and four tracks (no stage)."""
    shipment = await make_shipment(client, ws)
    job = await ok(
        await client.post(URL, json={"resource": "shipments"}, headers=ws.headers()), 202
    )
    assert "stage" not in job["columns"]
    assert await _run(ws, storage, job["id"]) == "ready"
    data = (await _content(storage, ws, job["id"], "csv")).decode("utf-8-sig")
    header, *body = list(csv.reader(io.StringIO(data)))
    row = dict(zip(header, body[0], strict=True))
    assert row["Number"] == shipment["ref"]
    assert (row["Status"], row["Phase"]) == ("open", "planning")
    assert (row["Operations"], row["Documents"], row["Money"], row["Regulatory"]) == (
        "planning",
        "not_started",
        "not_invoiced",
        "not_started",
    )


async def test_product_xlsx_search_matches_hs_prefix_and_sku(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    from tests.integration.products.support import product

    await product(client, ws, sku="QA1215-SB", name="Synthetic benzoate", hs_code="29163100")
    await product(client, ws, sku="QA1215-ACE", name="Acetone")
    for query in ("291631", "1215-SB", "Synthetic benzoete"):
        job = await ok(
            await client.post(
                URL,
                json={
                    "resource": "products",
                    "format": "xlsx",
                    "columns": ["sku"],
                    "filters": {"q": query},
                },
                headers=ws.headers(),
            ),
            202,
        )
        await _run(ws, storage, job["id"])
        book = load_workbook(io.BytesIO(await _content(storage, ws, job["id"], "xlsx")))
        assert book.active is not None
        assert list(book.active.values) == [("SKU",), ("QA1215-SB",)]


async def test_product_workbook_filters_hs_chapter_and_presence(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    from tests.integration.products.support import product

    await product(client, ws, sku="SB", name="Benzoate", hs_code="291631")
    await product(client, ws, sku="COT", name="Cotton", hs_code="520812")
    await product(client, ws, sku="NONE", name="No code", hs_code=None, hs_country=None)
    body = {"resource": "products", "format": "xlsx", "columns": ["sku"]}
    for filters, expected in [
        ({"hs_chapter": "29"}, ["SB"]),
        ({"hs_chapter_empty": True}, ["NONE"]),
        ({"hs_chapter_empty": False}, ["SB", "COT"]),
        ({"hs_chapter": "52", "q": "Cotton"}, ["COT"]),
    ]:
        job = await ok(
            await client.post(URL, json={**body, "filters": filters}, headers=ws.headers()), 202
        )
        await _run(ws, storage, job["id"])
        book = load_workbook(io.BytesIO(await _content(storage, ws, job["id"], "xlsx")))
        assert book.active is not None
        assert list(book.active.values) == [("SKU",), *((sku,) for sku in expected)]
    for resource, chapter in [("parties", "29"), ("products", "2%"), ("products", "291631")]:
        invalid = await client.post(
            URL,
            json={"resource": resource, "filters": {"hs_chapter": chapter}},
            headers=ws.headers(),
        )
        assert invalid.status_code == 422
