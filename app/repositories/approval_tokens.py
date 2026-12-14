"""One-time approval tokens (#125, table `approval_action_tokens` from #108; tenant table, RLS).

Only hashes are stored and looked up; a lookup in another workspace finds nothing (RLS).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select

from app.models.owner_channel import ApprovalActionToken
from app.repositories.base import BaseRepository


class ApprovalTokenRepository(BaseRepository[ApprovalActionToken]):
    model = ApprovalActionToken

    async def issue(
        self,
        *,
        tenant_id: uuid.UUID,
        approval_id: uuid.UUID,
        approval_version: int,
        membership_id: uuid.UUID,
        action: str,
        token_hash: str,
        expires_at: datetime,
    ) -> ApprovalActionToken:
        return await self.add(
            ApprovalActionToken(
                tenant_id=tenant_id,
                approval_id=approval_id,
                approval_version=approval_version,
                membership_id=membership_id,
                action=action,
                token_hash=token_hash,
                expires_at=expires_at,
            )
        )

    async def by_hash(self, token_hash: str, *, lock: bool = False) -> ApprovalActionToken | None:
        """The token row with this hash in the session's workspace; locked when deciding, so two
        taps of the same button are serialised (the second sees `used_at`)."""
        stmt = select(ApprovalActionToken).where(ApprovalActionToken.token_hash == token_hash)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()
