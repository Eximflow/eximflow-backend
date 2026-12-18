"""Purser conversations and messages (BUILD_PROMPT §8.11, ADR 0058).

A conversation belongs to one person (per-user conversation memory); RLS scopes it to the tenant
and the service scopes it to its owner. Messages keep references, never raw tool output: tool
calls with their arguments and status, record refs the tools returned, citations validated against
those refs, and the ids of the AI runs and approvals the turn produced.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.purser_constants import (
    ConversationStatus,
    PurserMessageStatus,
    PurserRole,
    StopReason,
)
from app.db.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin, enum_check


class PurserConversation(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "purser_conversations"
    __table_args__ = (
        enum_check("status", ConversationStatus),
        Index("ix_purser_conversations_user", "tenant_id", "user_id", "last_message_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # NULL covers unrestricted and legacy history. Never show it to restricted members.
    entity_access: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(Uuid()), default=None)
    access_key: Mapped[str | None] = mapped_column(String(64), default=None)
    title: Mapped[str | None] = mapped_column(String(200), default=None)
    status: Mapped[str] = mapped_column(String(16), default=ConversationStatus.ACTIVE)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(default=None)
    # Optional skill this conversation runs with (procedural memory, §11.1).
    skill_id: Mapped[uuid.UUID | None] = mapped_column(default=None)


class PurserMessage(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "purser_messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "seq"),
        enum_check("role", PurserRole),
        enum_check("status", PurserMessageStatus),
        enum_check("stop_reason", StopReason, nullable=True),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("purser_conversations.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default=PurserMessageStatus.COMPLETE)
    stop_reason: Mapped[str | None] = mapped_column(String(32), default=None)
    # [{"id", "name", "arguments", "status", "records": [{"type", "id", "label"}]}]
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # [{"type", "id", "label"}]: every citation was returned by a tool in this turn.
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Citations the model wrote that no tool returned (removed from the text, kept for review).
    rejected_citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Untrusted content (message bodies, document text) was read during this turn.
    read_untrusted: Mapped[bool] = mapped_column(default=False)
    ai_run_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid()), default=list)
    approval_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid()), default=list)
    memory_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid()), default=list)
    skill_version_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
