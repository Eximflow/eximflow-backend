"""S3-compatible storage (AWS S3 in cells, RustFS locally)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.clients.storage.base import content_disposition, tenant_key, tenant_root
from app.core.config import Settings
from app.core.tenancy import TenantContext

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client


def static_credentials(settings: Settings) -> dict[str, str]:
    """Explicit keys when both are set (RustFS locally); otherwise boto3's default chain (the ECS
    task role in a cell, ADR 0069), so no long-lived key needs to exist there."""
    key = settings.s3_access_key.get_secret_value() if settings.s3_access_key else ""
    secret = settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else ""
    if key and secret:
        return {"aws_access_key_id": key, "aws_secret_access_key": secret}
    return {}


class S3Storage:
    def __init__(self, settings: Settings) -> None:
        self._bucket = settings.s3_bucket
        self._download_origin = settings.s3_download_origin
        if self._download_origin:
            origin = urlsplit(self._download_origin)
            if (
                origin.scheme != "https"
                or not origin.hostname
                or origin.username is not None
                or origin.path not in ("", "/")
                or origin.query
                or origin.fragment
            ):
                raise ValueError("S3_DOWNLOAD_ORIGIN must be an HTTPS origin")
        self._client: S3Client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url or None,
            region_name=settings.s3_region,
            aws_access_key_id=static_credentials(settings).get("aws_access_key_id"),
            aws_secret_access_key=static_credentials(settings).get("aws_secret_access_key"),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=2,
                read_timeout=10,
                retries={"max_attempts": 2},
            ),
        )

    async def ping(self) -> None:
        await asyncio.to_thread(self._client.head_bucket, Bucket=self._bucket)

    async def ensure_bucket(self) -> None:
        try:
            await self.ping()
        except ClientError:
            await asyncio.to_thread(self._client.create_bucket, Bucket=self._bucket)

    async def put(self, ctx: TenantContext, key: str, data: bytes, content_type: str) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=tenant_key(ctx, key),
            Body=data,
            ContentType=content_type,
        )

    async def get(self, ctx: TenantContext, key: str) -> bytes:
        resp = await asyncio.to_thread(
            self._client.get_object, Bucket=self._bucket, Key=tenant_key(ctx, key)
        )
        return await asyncio.to_thread(resp["Body"].read)

    async def size(self, ctx: TenantContext, key: str) -> int | None:
        try:
            resp = await asyncio.to_thread(
                self._client.head_object, Bucket=self._bucket, Key=tenant_key(ctx, key)
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return int(resp["ContentLength"])

    async def list_keys(self, ctx: TenantContext, prefix: str = "") -> list[str]:
        root = tenant_root(ctx)
        if prefix:
            tenant_key(ctx, prefix)  # validates the prefix like a key

        def _list() -> list[str]:
            keys: list[str] = []
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=root + prefix
            )
            for page in pages:
                keys.extend(obj["Key"][len(root) :] for obj in page.get("Contents", []))
            return keys

        return await asyncio.to_thread(_list)

    async def delete(self, ctx: TenantContext, keys: Sequence[str]) -> None:
        full = [tenant_key(ctx, k) for k in keys]
        for start in range(0, len(full), 1000):  # DeleteObjects takes at most 1000 keys
            batch = full[start : start + 1000]
            await asyncio.to_thread(
                self._client.delete_objects,
                Bucket=self._bucket,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )

    async def signed_url(
        self,
        ctx: TenantContext,
        key: str,
        expires: timedelta,
        *,
        download_name: str | None = None,
    ) -> str:
        params: dict[str, str] = {"Bucket": self._bucket, "Key": tenant_key(ctx, key)}
        if download_name is not None:
            params["ResponseContentDisposition"] = content_disposition(download_name)
        signed = await asyncio.to_thread(
            self._client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=int(expires.total_seconds()),
        )
        if not self._download_origin:
            return signed
        # The VPS proxy restores the signed internal Host. Preserve the exact
        # path and query, including filename escaping and the signature.
        parts = urlsplit(signed)
        return f"{self._download_origin.rstrip('/')}{parts.path}?{parts.query}"
