"""Owner channel rows (#124, tables from #108): linked numbers and channel preferences.

`user_channels` is global (no RLS): every query here filters by `user_id` or by
`(channel, address)`, never lists the table. `member_channel_prefs` and `memberships` are tenant
tables, so joins through them stay inside the session's workspace (RLS).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, time

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import ReturningUpdate

from app.core.constants import MembershipStatus
from app.core.owner_channel_constants import UserChannelKind
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.membership import Membership
from app.models.owner_channel import MemberChannelPref, UserChannel
from app.models.user import User
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.reliability import OutboxRepository, TimerRepository

WHATSAPP = UserChannelKind.WHATSAPP.value


@dataclass(frozen=True)
class ErasableLink:
    """A link that still holds a number (#1092: its outbox items are masked before it is blanked)."""

    id: uuid.UUID
    user_id: uuid.UUID
    address: str


class UserChannelRepository(BaseRepository[UserChannel]):
    model = UserChannel

    async def live_for_user(
        self, user_id: uuid.UUID, *, channel: str = WHATSAPP, lock: bool = False
    ) -> UserChannel | None:
        """The user's one live (not revoked) link on `channel`, verified or pending."""
        stmt = select(UserChannel).where(
            UserChannel.user_id == user_id,
            UserChannel.channel == channel,
            UserChannel.revoked_at.is_(None),
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def verified_by_address(
        self, address: str, *, channel: str = WHATSAPP, lock: bool = False
    ) -> UserChannel | None:
        """The live verified link of a number (at most one platform-wide)."""
        stmt = select(UserChannel).where(
            UserChannel.channel == channel,
            UserChannel.address == address,
            UserChannel.verified_at.is_not(None),
            UserChannel.revoked_at.is_(None),
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def release_tenant(self, tenant_id: uuid.UUID) -> int:
        """A purged workspace is no longer anyone's active workspace on the channel."""
        result = await self.db.execute(
            update(UserChannel)
            .where(UserChannel.active_tenant_id == tenant_id)
            .values(active_tenant_id=None)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def _blanking(at: datetime) -> dict[str, object]:
        """What erasing a link sets (#1076): the number and everything that proves it."""
        return {
            "address": None,
            "address_erased_at": at,
            "verification_hash": None,
            "verification_expires_at": None,
            "verification_attempts": 0,
            "locale": None,
            "opted_in_at": None,
            "active_tenant_id": None,
            "last_inbound_at": None,
            "version": UserChannel.version + 1,
        }

    async def holding_for_user(self, user_id: uuid.UUID) -> list[ErasableLink]:
        """The user's links that still hold a number."""
        stmt = select(UserChannel.id, UserChannel.user_id, UserChannel.address).where(
            UserChannel.user_id == user_id, UserChannel.address.is_not(None)
        )
        return [ErasableLink(r[0], r[1], str(r[2])) for r in (await self.db.execute(stmt)).all()]

    async def holding_revoked(self, before: datetime, limit: int) -> list[ErasableLink]:
        """Up to `limit` links revoked before `before` that still hold a number, oldest first."""
        stmt = (
            select(UserChannel.id, UserChannel.user_id, UserChannel.address)
            .where(UserChannel.revoked_at < before, UserChannel.address.is_not(None))
            .order_by(UserChannel.revoked_at)
            .limit(limit)
        )
        return [ErasableLink(r[0], r[1], str(r[2])) for r in (await self.db.execute(stmt)).all()]

    async def blank_ids(self, ids: Sequence[uuid.UUID], at: datetime) -> int:
        """Blank the given revoked links that still hold a number (a link not yet revoked is
        left alone; `revoke_for_user` goes first). Returns the count."""
        stmt: ReturningUpdate[tuple[uuid.UUID]] = (
            update(UserChannel)
            .where(
                UserChannel.id.in_(list(ids)),
                UserChannel.address.is_not(None),
                UserChannel.revoked_at.is_not(None),
            )
            .values(**self._blanking(at))
            .returning(UserChannel.id)
        )
        return len((await self.db.execute(stmt)).all())

    async def revoke_for_user(self, user_id: uuid.UUID, at: datetime) -> None:
        """Revoke every live link of the user."""
        await self.db.execute(
            update(UserChannel)
            .where(UserChannel.user_id == user_id, UserChannel.revoked_at.is_(None))
            .values(revoked_at=at, active_tenant_id=None, version=UserChannel.version + 1)
        )


class MemberChannelPrefRepository(BaseRepository[MemberChannelPref]):
    model = MemberChannelPref

    async def for_membership(
        self, membership_id: uuid.UUID, *, channel: str = WHATSAPP, lock: bool = False
    ) -> MemberChannelPref | None:
        stmt = select(MemberChannelPref).where(
            MemberChannelPref.membership_id == membership_id,
            MemberChannelPref.channel == channel,
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()


@dataclass(frozen=True)
class WhatsAppTarget:
    """A member of the session's workspace with a live verified number and their choices here."""

    user_id: uuid.UUID
    membership_id: uuid.UUID
    user_channel_id: uuid.UUID
    address: str
    kinds: tuple[str, ...]
    quiet_hours_start: time | None
    quiet_hours_end: time | None
    timezone: str | None
    user_timezone: str | None
    last_inbound_at: datetime | None


class OwnerChannelDirectory:
    """Joins across memberships (RLS), preferences (RLS) and the global links."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def active_membership(self, user_id: uuid.UUID) -> uuid.UUID | None:
        stmt = select(Membership.id).where(
            Membership.user_id == user_id,
            Membership.status == MembershipStatus.ACTIVE.value,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def whatsapp_targets(
        self, user_ids: Sequence[uuid.UUID], *, channel: str = WHATSAPP
    ) -> dict[uuid.UUID, WhatsAppTarget]:
        if not user_ids:
            return {}
        stmt = (
            select(Membership, MemberChannelPref, UserChannel, User.timezone)
            .join(
                MemberChannelPref,
                (MemberChannelPref.membership_id == Membership.id)
                & (MemberChannelPref.channel == channel),
            )
            .join(
                UserChannel,
                (UserChannel.user_id == Membership.user_id)
                & (UserChannel.channel == channel)
                & UserChannel.verified_at.is_not(None)
                & UserChannel.revoked_at.is_(None)
                & UserChannel.address.is_not(None),
            )
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.user_id.in_(list(user_ids)),
                Membership.status == MembershipStatus.ACTIVE.value,
                User.is_active.is_(True),
            )
        )
        out: dict[uuid.UUID, WhatsAppTarget] = {}
        for membership, pref, link, user_tz in (await self.db.execute(stmt)).all():
            out[membership.user_id] = WhatsAppTarget(
                user_id=membership.user_id,
                membership_id=membership.id,
                user_channel_id=link.id,
                address=link.address or "",  # live links always have one (#1076)
                kinds=tuple(str(k) for k in pref.kinds or []),
                quiet_hours_start=pref.quiet_hours_start,
                quiet_hours_end=pref.quiet_hours_end,
                timezone=pref.timezone,
                user_timezone=user_tz,
                last_inbound_at=link.last_inbound_at,
            )
        return out


@dataclass(frozen=True)
class OwnerChannelRepositories:
    user_channels: UserChannelRepository
    prefs: MemberChannelPrefRepository
    directory: OwnerChannelDirectory
    audit: AuditRepository
    events: EventRepository
    outbox: OutboxRepository
    timers: TimerRepository

    @classmethod
    def on(cls, db: AsyncSession) -> OwnerChannelRepositories:
        return cls(
            UserChannelRepository(db),
            MemberChannelPrefRepository(db),
            OwnerChannelDirectory(db),
            AuditRepository(db),
            EventRepository(db),
            OutboxRepository(db),
            TimerRepository(db),
        )


type OwnerChannelScope = Callable[
    [TenantContext], AbstractAsyncContextManager[OwnerChannelRepositories]
]


def owner_channel_scope(sessions: SessionMaker) -> OwnerChannelScope:
    """One tenant transaction per call: linking commits a wrong-code attempt before refusing."""

    @asynccontextmanager
    async def scope(ctx: TenantContext) -> AsyncIterator[OwnerChannelRepositories]:
        async with tenant_session(ctx, sessions) as s:
            yield OwnerChannelRepositories.on(s)

    return scope
