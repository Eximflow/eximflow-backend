"""`Idempotency-Key` support for writes (BUILD_PROMPT §3.3).

A retried request with the same key and the same body gets the stored response, without running
the write again. The same key with a different body is refused.

Responses that carry secrets (bank details, ADR 0079) pass `reload`: the store then keeps only the
record's id and a replay reads the record again, so no plaintext copy sits in `idempotency_keys`
and the replay is masked for whoever sends it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

from pydantic import BaseModel

from app.core import clock
from app.core.exceptions import BadRequestError, ConflictError
from app.core.tenancy import TenantContext
from app.models.outbox import IdempotencyRecord
from app.repositories.reliability import IdempotencyRepository

TTL = timedelta(hours=24)
MAX_KEY_LENGTH = 200


def request_hash(method: str, path: str, body: BaseModel | None) -> str:
    payload = body.model_dump(mode="json") if body is not None else None
    raw = json.dumps([method.upper(), path, payload], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class IdempotencyService:
    def __init__(self, ctx: TenantContext, records: IdempotencyRepository) -> None:
        self._ctx = ctx
        self._records = records

    async def run[T: BaseModel](
        self,
        key: str | None,
        *,
        method: str,
        path: str,
        body: BaseModel | None,
        status: int,
        call: Callable[[], Awaitable[T]],
        model: type[T],
        serialize: bool = False,
        reload: Callable[[uuid.UUID], Awaitable[T]] | None = None,
    ) -> T:
        if key is None:
            return await call()
        key = key.strip()
        if not key or len(key) > MAX_KEY_LENGTH:
            raise BadRequestError("Idempotency-Key must be 1-200 characters.")
        if serialize:
            await self._records.lock_key(self._ctx.tenant_id, key)
        fingerprint = request_hash(method, path, body)
        now = clock.now()
        existing = await self._records.find_live(key, now=now)
        if existing is not None:
            if existing.request_hash != fingerprint or existing.path != path:
                raise ConflictError(
                    "This Idempotency-Key was already used for a different request."
                )
            if reload is not None:
                return await reload(uuid.UUID(str(existing.response_body["id"])))
            return model.model_validate(existing.response_body)
        result = await call()
        stored = (
            result.model_dump(mode="json", include={"id"})
            if reload is not None
            else result.model_dump(mode="json")
        )
        await self._records.add(
            IdempotencyRecord(
                tenant_id=self._ctx.tenant_id,
                key=key,
                method=method.upper(),
                path=path,
                request_hash=fingerprint,
                response_status=status,
                response_body=stored,
                expires_at=now + TTL,
            )
        )
        return result
