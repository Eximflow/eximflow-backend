"""Rows Purser on the owner's WhatsApp and the daily brief read beyond their own services (#130):
a per-member lock, whether a reply or brief is already queued, and the after-commit hook."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.after_commit import after_commit
from app.models.outbox import OutboxItem


class OwnerPurserRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def lock(self, key: str) -> None:
        """Serialise work on one member-channel inside the transaction."""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
        )

    async def queued(self, idempotency_key: str) -> bool:
        """An outbox item with this key exists in the session's workspace (RLS)."""
        stmt = select(exists().where(OutboxItem.idempotency_key == idempotency_key))
        return bool((await self.db.execute(stmt)).scalar())

    def after_commit(self, callback: Callable[[], Awaitable[None]]) -> None:
        after_commit(self.db, callback)
