"""Content-addressed storage and signed URLs on real S3-compatible storage (RustFS, ADR 0007)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import get_object_storage
from app.clients.storage.s3 import S3Storage
from app.core.config import Settings
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from tests.integration.conftest import Workspace
from tests.integration.documents.conftest import URL, render, uploaded
from tests.synthetic_documents import BL_LINES, pdf


@pytest.fixture(scope="module")
async def s3(stack_settings: Settings) -> S3Storage:
    storage = S3Storage(stack_settings)
    await storage.ensure_bucket()
    return storage


@pytest.fixture
def app(app: FastAPI, s3: S3Storage) -> FastAPI:
    app.dependency_overrides[get_object_storage] = lambda: s3
    return app


async def test_signed_url_serves_the_object_as_an_attachment(s3: S3Storage) -> None:
    ctx = TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.SYSTEM)
    data = pdf()
    await s3.put(ctx, "documents/sha256/ab/abc", data, "application/pdf")
    url = await s3.signed_url(
        ctx, "documents/sha256/ab/abc", timedelta(minutes=5), download_name="Rechnung Müller.pdf"
    )
    assert f"tenants/{ctx.tenant_id}/documents/sha256/ab/abc" in url
    async with httpx.AsyncClient() as http:
        r = await http.get(url)
    assert r.status_code == 200
    assert r.content == data
    disposition = r.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="Rechnung M_ller.pdf"')
    assert "UTF-8''Rechnung%20M%C3%BCller.pdf" in disposition


async def test_signed_url_expires(s3: S3Storage) -> None:
    ctx = TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.SYSTEM)
    await s3.put(ctx, "k", b"x", "text/plain")
    url = await s3.signed_url(ctx, "k", timedelta(seconds=1))
    tampered = url.replace("X-Amz-Expires=1", "X-Amz-Expires=3600")
    async with httpx.AsyncClient() as http:
        assert (await http.get(tampered)).status_code == 403


async def test_upload_render_and_fetch_pages_on_real_storage(
    client: httpx.AsyncClient, ws: Workspace, s3: S3Storage
) -> None:
    body = await uploaded(client, ws, pdf([BL_LINES]), document_type_code="BL_DRAFT")
    assert (await render(ws, s3, body["id"])).value == "rendered"
    async with httpx.AsyncClient() as http:
        download = (await client.get(f"{URL}/{body['id']}/download", headers=ws.headers())).json()
        original = await http.get(download["url"])
        assert original.status_code == 200
        assert original.content == pdf([BL_LINES])
        page = await client.get(f"{URL}/{body['id']}/pages/1.png", headers=ws.headers())
        assert page.status_code == 307
        image = await http.get(page.headers["location"])
        assert image.status_code == 200
        assert image.content.startswith(b"\x89PNG")
        assert image.headers["content-type"] == "image/png"
        detail = await client.get(f"{URL}/{body['id']}?signed_pages=true", headers=ws.headers())
        assert detail.status_code == 200
        assert detail.headers["cache-control"] == "no-store"
        direct = await http.get(detail.json()["pages"][0]["image_url"])
        assert direct.status_code == 200
        assert direct.content == image.content
