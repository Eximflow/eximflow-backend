"""Erasing a user's linked numbers (#1076, #1092, ADR 0210 §7): data minimisation for phone numbers.

`user_channels` is global and the app may not DELETE from it, so erasing means revoking every live
link and blanking it (number, code hash, locale, opt-in); the row stays for the references that
point at it. The number is also copied into the payload of the link's `owner_whatsapp.send` outbox
items (`payload.to`), which sit in the workspaces' own tables: before a link is blanked, those
items are cancelled (when still pending) and their number replaced by the masked form, one
workspace transaction each (the user's workspaces come from `user_workspaces`). The link is
blanked last, so a failure part-way leaves it holding its number and the next run finishes the
job. The future per-user erasure flow calls `erase_user_channels`; the hourly purge does the same
for links revoked past the retention window. Nothing here logs or raises with the number.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime

from app.core import clock
from app.core.constants import ActorType
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import (
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    QUIET_RELEASE_TIMER,
)
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.membership import MembershipRepository
from app.repositories.owner_channel import ErasableLink, UserChannelRepository
from app.repositories.reliability import OutboxRepository, TimerRepository
from app.services.owner_channel_service import mask_address

log = get_logger("owner_channel")


class OwnerChannelErasure:
    def __init__(self, sessions: SessionMaker) -> None:
        self._sessions = sessions

    async def erase_user_channels(self, user_id: uuid.UUID, *, at: datetime | None = None) -> int:
        """Revoke and blank every link of the user, and mask their numbers in outbox items.
        Idempotent: a second call returns 0."""
        when = at or clock.now()
        async with system_session(self._sessions) as s:
            repo = UserChannelRepository(s)
            await repo.revoke_for_user(user_id, when)
            links = await repo.holding_for_user(user_id)
        count = await self._blank(links, when)
        log.info("user_channels_erased", user_id=str(user_id), count=count)
        return count

    async def purge_revoked(self, before: datetime, limit: int, *, at: datetime) -> int:
        """Blank up to `limit` links revoked before `before` (the hourly retention purge)."""
        async with system_session(self._sessions) as s:
            links = await UserChannelRepository(s).holding_revoked(before, limit)
        return await self._blank(links, at)

    async def _blank(self, links: list[ErasableLink], at: datetime) -> int:
        if not links:
            return 0
        by_user: dict[uuid.UUID, list[ErasableLink]] = defaultdict(list)
        for link in links:
            by_user[link.user_id].append(link)
        for user_id, user_links in by_user.items():
            await self._mask_outbox(user_id, user_links)
        async with system_session(self._sessions) as s:
            return await UserChannelRepository(s).blank_ids([link.id for link in links], at)

    async def _mask_outbox(self, user_id: uuid.UUID, links: list[ErasableLink]) -> None:
        async with system_session(self._sessions) as s:
            workspaces = await MembershipRepository(s).workspaces_for_user(user_id)
        for tenant_id in sorted({w.tenant_id for w in workspaces}, key=str):
            ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
            async with tenant_session(ctx, self._sessions) as s:
                outbox = OutboxRepository(s)
                timers = TimerRepository(s)
                for link in links:
                    # Timers first: a held alert must not be queued after the mask.
                    await timers.mask_item_recipient(
                        kind=QUIET_RELEASE_TIMER,
                        subject_type=OWNER_WHATSAPP_SUBJECT,
                        subject_id=link.id,
                        mask=mask_address(link.address),
                    )
                    await outbox.mask_recipient(
                        subject_type=OWNER_WHATSAPP_SUBJECT,
                        subject_id=link.id,
                        kind=OWNER_WHATSAPP_SEND_KIND,
                        mask=mask_address(link.address),
                    )
