"""The owner channel (ADR 0210 §7, ADR 0463): linked personal numbers, what each member wants on
WhatsApp, and one-time approval button tokens.

`user_channels` is **global** (no `tenant_id`, no row-level security, like `users`): the owner
WhatsApp webhook must find the user from the sender's number before it knows the workspace. It
must only be reached through code paths that filter by `user_id` or by `(channel, address)`, and
rows are never deleted by the app (unlinking sets `revoked_at`; the app role has no DELETE).
`member_channel_prefs` and `approval_action_tokens` are tenant tables under forced RLS.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.owner_channel_constants import E164_PATTERN, ApprovalTokenAction, UserChannelKind
from app.db.base import (
    AuditMixin,
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    VersionMixin,
    enum_check,
)


class UserChannel(UUIDPrimaryKeyMixin, TimestampMixin, VersionMixin, Base):
    """A user's personal number on a channel. Global: see the module docstring."""

    __tablename__ = "user_channels"
    __table_args__ = (
        enum_check("channel", UserChannelKind),
        # #1076: a link revoked past the retention window is blanked, never deleted.
        CheckConstraint(f"address IS NULL OR address ~ '{E164_PATTERN}'", name="address_e164"),
        CheckConstraint(
            "(address IS NULL) = (address_erased_at IS NOT NULL)"
            " AND (address_erased_at IS NULL OR revoked_at IS NOT NULL)",
            name="erased_only_when_revoked",
        ),
        CheckConstraint(
            "(verification_hash IS NULL) = (verification_expires_at IS NULL)",
            name="verification_pair",
        ),
        CheckConstraint("verification_attempts >= 0", name="attempts_non_negative"),
        # One live verified link per number across the platform.
        Index(
            "uq_user_channels_live_address",
            "channel",
            "address",
            unique=True,
            postgresql_where=text("verified_at IS NOT NULL AND revoked_at IS NULL"),
        ),
        # One live link per user per channel.
        Index(
            "uq_user_channels_live_user",
            "user_id",
            "channel",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    channel: Mapped[str] = mapped_column(String(16))
    # E.164, e.g. "+971501234567". NULL only once erased (`address_erased_at`), which needs a
    # revoked link.
    address: Mapped[str | None] = mapped_column(String(16), default=None)
    # HMAC-SHA256 hex of the one-time code, with its expiry; both NULL when none is pending.
    verification_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    verification_expires_at: Mapped[datetime | None] = mapped_column(default=None)
    verification_attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    verified_at: Mapped[datetime | None] = mapped_column(default=None)
    opted_in_at: Mapped[datetime | None] = mapped_column(default=None)
    locale: Mapped[str | None] = mapped_column(String(16), default=None)
    # The workspace commands from this number act in (a user can belong to several).
    active_tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), default=None
    )
    # Phone approvals are suspended until then after a number change or re-registration.
    suspended_until: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    # --- #124 (migration 0907): the member's last message from this number; free text is allowed
    # within 24 hours of it (WhatsApp's service window), templates otherwise.
    last_inbound_at: Mapped[datetime | None] = mapped_column(default=None)
    # --- #1076 (migration 0914): when the number and verification data were blanked.
    address_erased_at: Mapped[datetime | None] = mapped_column(default=None)


class MemberChannelPref(
    UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, AuditMixin, VersionMixin, Base
):
    """What a member wants sent on a channel. `kinds` starts empty: nothing is sent until the
    member opts in to kinds."""

    __tablename__ = "member_channel_prefs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "membership_id", "channel"),
        enum_check("channel", UserChannelKind),
        CheckConstraint(
            "(quiet_hours_start IS NULL) = (quiet_hours_end IS NULL)", name="quiet_hours_pair"
        ),
    )

    membership_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memberships.id", ondelete="CASCADE")
    )
    channel: Mapped[str] = mapped_column(String(16))
    kinds: Mapped[list[Any]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    quiet_hours_start: Mapped[time | None] = mapped_column(default=None)
    quiet_hours_end: Mapped[time | None] = mapped_column(default=None)
    timezone: Mapped[str | None] = mapped_column(String(64), default=None)


class ApprovalActionToken(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """A one-time approval button (ADR 0210 §7): only its SHA-256 hash is stored, it is bound to
    one approval version and one member, and it expires after `APPROVAL_TOKEN_TTL`."""

    __tablename__ = "approval_action_tokens"
    __table_args__ = (
        enum_check("action", ApprovalTokenAction),
        CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name="token_hash_hex"),
        Index("ix_approval_action_tokens_approval", "tenant_id", "approval_id"),
    )

    approval_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("approvals.id", ondelete="CASCADE"))
    approval_version: Mapped[int]
    membership_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("memberships.id", ondelete="CASCADE")
    )
    action: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)
