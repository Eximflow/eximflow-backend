"""Member WhatsApp (#659, ADR 0217): the member's latest open conversation on the channel, for the
60-second grouping rule. Runs inside the workspace's tenant session (RLS)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.models.message import MessageThread


@dataclass(frozen=True, slots=True)
class RecentThread:
    id: uuid.UUID
    external_thread_id: str
    last_message_at: datetime


def member_thread_prefix(user_id: uuid.UUID) -> str:
    return f"member:{user_id}:"


class MemberWhatsAppRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def recent_member_thread(
        self, user_id: uuid.UUID, since: datetime
    ) -> RecentThread | None:
        """The member's most recent not-archived `whatsapp_member` thread whose last message is at
        or after `since`, or None."""
        prefix = member_thread_prefix(user_id)
        stmt = (
            select(
                MessageThread.id, MessageThread.external_thread_id, MessageThread.last_message_at
            )
            .where(
                MessageThread.channel == ThreadChannel.WHATSAPP_MEMBER.value,
                MessageThread.provider == IntegrationProvider.WHATSAPP.value,
                MessageThread.external_thread_id.startswith(prefix, autoescape=True),
                MessageThread.archived_at.is_(None),
                MessageThread.last_message_at.is_not(None),
                MessageThread.last_message_at >= since,
            )
            .order_by(MessageThread.last_message_at.desc(), MessageThread.id.desc())
            .limit(1)
            # Identity lookup for the write path (like `find_external`), not a response.
            .execution_options(entity_scope=False)
        )
        row = (await self.db.execute(stmt)).first()
        if row is None or row[1] is None or row[2] is None:
            return None
        return RecentThread(id=row[0], external_thread_id=row[1], last_message_at=row[2])
