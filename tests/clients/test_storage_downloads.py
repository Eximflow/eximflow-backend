"""Private storage links through the VPS HTTPS proxy."""

import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app.clients.storage.s3 import S3Storage
from app.core.config import Settings
from app.core.constants import ActorType
from app.core.tenancy import TenantContext


@pytest.mark.parametrize("origin", [None, "https://staging-api.example.test/"])
async def test_signed_download(origin: str | None) -> None:
    storage = S3Storage(
        Settings(
            _env_file=None,
            s3_endpoint_url="http://rustfs:9000",
            s3_bucket="eximflow",
            s3_download_origin=origin,
        )
    )
    ctx = TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.SYSTEM)
    url = urlsplit(
        await storage.signed_url(
            ctx, "files/a b.pdf", timedelta(seconds=90), download_name="quote.pdf"
        )
    )
    assert url.netloc == ("staging-api.example.test" if origin else "rustfs:9000")
    assert url.scheme == ("https" if origin else "http")
    assert url.path == f"/eximflow/tenants/{ctx.tenant_id}/files/a%20b.pdf"
    query = parse_qs(url.query)
    assert query["X-Amz-Expires"] == ["90"]
    assert query["X-Amz-Signature"]
    assert "quote.pdf" in query["response-content-disposition"][0]


def test_reject_public_http() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        S3Storage(Settings(_env_file=None, s3_download_origin="http://example.test"))
