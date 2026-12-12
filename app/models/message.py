"""Inbox: threads, messages, their dedupe keys and attachments (BUILD_PROMPT §4, §8.1; ADR 0035).

`messages` is append-only and large, so it is range-partitioned by month on `created_at`
(ADR 0006). Postgres can't enforce a unique key across partitions without the partition key, so
"one message per provider message id" lives in `message_keys` (a small unique index) and inbound
ingestion inserts the key first. Message bodies live in object storage; rows keep a preview.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.ids import new_id
from app.core.integration_constants import (
    IntegrationProvider,
    LinkStatus,
    MessageDirection,
    RiskFlag,
    ThreadChannel,
)
from app.db.base import (
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    enum_array_check,
    enum_check,
)


class MessageThread(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "message_threads"
    __table_args__ = (
        enum_check("channel", ThreadChannel),
        enum_check("provider", IntegrationProvider),
        enum_check("link_status", LinkStatus),
        enum_array_check("risk_flags", RiskFlag),
        UniqueConstraint("tenant_id", "provider", "external_thread_id"),
        Index("ix_message_threads_recent", "tenant_id", "last_message_at", "id"),
        Index("ix_message_threads_link_status", "tenant_id", "link_status"),
        Index("ix_message_threads_risk", "risk_flags", postgresql_using="gin"),
        # Lookups and FK checks by shipment_id (M12 load test, migration 0031).
        Index(
            "ix_message_threads_shipment_id",
            "shipment_id",
            postgresql_where=text("shipment_id IS NOT NULL"),
        ),
        # Lookups and FK checks by party_id (M12 load test, migration 0031).
        Index(
            "ix_message_threads_party_id", "party_id", postgresql_where=text("party_id IS NOT NULL")
        ),
        # Lookups and FK checks by order_id (M12 load test, migration 0031).
        Index(
            "ix_message_threads_order_id", "order_id", postgresql_where=text("order_id IS NOT NULL")
        ),
        # "Mine" in the inbox (migration 0053).
        Index(
            "ix_message_threads_assigned_to",
            "tenant_id",
            "assigned_to",
            postgresql_where=text("assigned_to IS NOT NULL"),
        ),
    )

    channel: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(16))
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("integration_connections.id", ondelete="SET NULL"), default=None
    )
    # Gmail threadId, Outlook conversationId, WhatsApp sender number; NULL starts a new thread.
    external_thread_id: Mapped[str | None] = mapped_column(String(255), default=None)
    subject: Mapped[str | None] = mapped_column(String(500), default=None)
    participants: Mapped[list[str]] = mapped_column(ARRAY(String(320)), default=list)
    # Matched by sender domain against parties. Links are SET NULL: a conversation outlives them.
    party_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("parties.id", ondelete="SET NULL"), default=None
    )
    shipment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("shipments.id", ondelete="SET NULL"), default=None
    )
    # The customer's order (a sales order, ADR 0040).
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("sales_orders.id", ondelete="SET NULL"), default=None
    )
    link_status: Mapped[str] = mapped_column(String(16), default=LinkStatus.NEEDS_LINKING)
    linked_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    linked_at: Mapped[datetime | None] = mapped_column(default=None)
    # One-line AI summary; filled by the intake workflow in a later wave.
    summary: Mapped[str | None] = mapped_column(String(500), default=None)
    risk_flags: Mapped[list[str]] = mapped_column(ARRAY(String(32)), default=list)
    # [{"flag", "detail", "evidence", "message_id"}]: why each flag was raised.
    risk_details: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Held threads wait for a person: no automation acts on them (bank changes always, §12).
    held: Mapped[bool] = mapped_column(default=False)
    hold_reason: Mapped[str | None] = mapped_column(String(32), default=None)
    # [{"kind", "value", "source", "message_id"}]: PO/booking/BL/container/invoice numbers found.
    candidate_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    message_count: Mapped[int] = mapped_column(default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(default=None)
    last_message_preview: Mapped[str | None] = mapped_column(String(300), default=None)
    # Inbox by hand (ADR 0097): the member who handles it, read and archived state (shared by
    # the team), and the ETag of `PATCH /inbox/threads/{id}`. A newer message brings an archived
    # conversation back and makes it unread.
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(default=None)
    assigned_at: Mapped[datetime | None] = mapped_column(default=None)
    read_at: Mapped[datetime | None] = mapped_column(default=None)
    read_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    archived_at: Mapped[datetime | None] = mapped_column(default=None)
    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))


class Message(TenantMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (
        enum_check("channel", ThreadChannel),
        enum_check("provider", IntegrationProvider),
        enum_check("direction", MessageDirection),
        enum_array_check("risk_flags", RiskFlag),
        Index("ix_messages_thread", "thread_id", "sent_at"),
        Index("ix_messages_id", "id"),
        {"postgresql_partition_by": "RANGE (created_at)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(primary_key=True, server_default=func.now())
    thread_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message_threads.id", ondelete="CASCADE")
    )
    connection_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    channel: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(16))
    direction: Mapped[str] = mapped_column(String(16))
    provider_message_id: Mapped[str] = mapped_column(String(255))
    from_address: Mapped[str | None] = mapped_column(String(320), default=None)
    from_name: Mapped[str | None] = mapped_column(String(200), default=None)
    to_addresses: Mapped[list[str]] = mapped_column(ARRAY(String(320)), default=list)
    cc_addresses: Mapped[list[str]] = mapped_column(ARRAY(String(320)), default=list)
    subject: Mapped[str | None] = mapped_column(String(500), default=None)
    sent_at: Mapped[datetime | None] = mapped_column(default=None)
    preview: Mapped[str] = mapped_column(String(300), default="")
    # Object storage keys (tenant-prefixed by the storage client); bodies are never in the row.
    body_text_key: Mapped[str | None] = mapped_column(String(300), default=None)
    body_html_key: Mapped[str | None] = mapped_column(String(300), default=None)
    body_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    language: Mapped[str | None] = mapped_column(String(16), default=None)
    # WhatsApp forwarding path: a member forwarded someone else's message to the business number.
    is_forwarded: Mapped[bool] = mapped_column(default=False)
    forwarded_by: Mapped[str | None] = mapped_column(String(320), default=None)
    original_from: Mapped[str | None] = mapped_column(String(320), default=None)
    # Threading and authenticity headers only (Message-ID, References, Authentication-Results...).
    headers: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    risk_flags: Mapped[list[str]] = mapped_column(ARRAY(String(32)), default=list)
    attachment_count: Mapped[int] = mapped_column(default=0)
    # --- #659 member WhatsApp: the member who brought it in (no FK: `messages` is partitioned).
    sent_by_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)


class MessageKey(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """Idempotent inbound: one row per (tenant, provider, provider message id)."""

    __tablename__ = "message_keys"
    __table_args__ = (
        enum_check("provider", IntegrationProvider),
        UniqueConstraint("tenant_id", "provider", "provider_message_id"),
        # One key per message: other tables reference a message through it (ADR 0040).
        UniqueConstraint("message_id"),
    )

    provider: Mapped[str] = mapped_column(String(16))
    provider_message_id: Mapped[str] = mapped_column(String(255))
    message_id: Mapped[uuid.UUID]
    message_created_at: Mapped[datetime]


class MessageAttachment(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "message_attachments"
    __table_args__ = (
        Index("ix_message_attachments_message", "message_id"),
        # Lookups and FK checks by document_id (M12 load test, migration 0031).
        Index(
            "ix_message_attachments_document_id",
            "document_id",
            postgresql_where=text("document_id IS NOT NULL"),
        ),
    )

    # No foreign key into the partitioned `messages` (it would need created_at too, ADR 0015).
    message_id: Mapped[uuid.UUID]
    thread_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message_threads.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(300))
    mime_type: Mapped[str | None] = mapped_column(String(200), default=None)
    size_bytes: Mapped[int | None] = mapped_column(default=None)
    # Content-addressed (BUILD_PROMPT §3.3); NULL until the bytes are fetched from the provider.
    sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    storage_key: Mapped[str | None] = mapped_column(String(300), default=None)
    provider_ref: Mapped[str | None] = mapped_column(String(500), default=None)
    # The extracted document, once Document reading has processed it.
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL"), default=None
    )
    risk_reason: Mapped[str | None] = mapped_column(String(120), default=None)
