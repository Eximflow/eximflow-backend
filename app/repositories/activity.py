"""Audit log + domain events: append and read back (tenant-scoped).

Every appended domain event is also published to the live stream once its transaction commits
(ADR 0028); a rolled-back event is never published.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import partial
from typing import Any

from pydantic import JsonValue
from pydantic_core import to_jsonable_python
from sqlalchemy import and_, or_, select

from app.clients.stream.base import StreamMessage
from app.clients.stream.factory import get_stream_bus
from app.core import clock
from app.core.ids import new_id, uuid7_time
from app.core.tenancy import TenantContext
from app.db.after_commit import after_commit
from app.models.audit import AuditLog, DomainEvent
from app.repositories import event_hooks
from app.repositories.base import BaseRepository


async def _publish(message: StreamMessage) -> None:
    await get_stream_bus().publish(message)


class AuditRepository(BaseRepository[AuditLog]):
    model = AuditLog

    async def record(
        self,
        ctx: TenantContext,
        *,
        action: str,
        subject_type: str,
        subject_id: uuid.UUID | None,
        summary: str | None = None,
        changes: dict[str, Any] | None = None,
        ai_run_id: uuid.UUID | None = None,
    ) -> AuditLog:
        return await self.add(
            AuditLog(
                tenant_id=ctx.tenant_id,
                actor_type=ctx.actor_type.value,
                actor_id=ctx.actor_id,
                action=action,
                subject_type=subject_type,
                subject_id=subject_id,
                summary=summary,
                changes=changes or {},
                request_id=ctx.request_id,
                ai_run_id=ai_run_id,
            )
        )

    async def search(
        self,
        *,
        subject_type: str | None,
        subject_id: uuid.UUID | None,
        actor_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[list[AuditLog], str | None]:
        stmt = select(AuditLog)
        if subject_type:
            stmt = stmt.where(AuditLog.subject_type == subject_type)
        if subject_id:
            stmt = stmt.where(AuditLog.subject_id == subject_id)
        if actor_id:
            stmt = stmt.where(AuditLog.actor_id == actor_id)
        return await self.page(
            stmt,
            sort=[AuditLog.created_at, AuditLog.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )


class EventRepository(BaseRepository[DomainEvent]):
    model = DomainEvent

    async def exists_of_type(self, type: str) -> bool:
        """Whether this tenant has any event of `type` (e.g. the demo seed's completion mark)."""
        stmt = select(DomainEvent.id).where(DomainEvent.type == type).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def append(
        self,
        ctx: TenantContext,
        *,
        type: str,
        subject_type: str,
        subject_id: uuid.UUID | None,
        payload: dict[str, Any] | None = None,
    ) -> DomainEvent:
        event = await self.add(
            DomainEvent(
                id=new_id(),
                tenant_id=ctx.tenant_id,
                type=type,
                subject_type=subject_type,
                subject_id=subject_id,
                actor_type=ctx.actor_type.value,
                actor_id=ctx.actor_id,
                payload=payload or {},
            )
        )
        message = StreamMessage(
            id=event.id,
            tenant_id=ctx.tenant_id,
            type=type,
            subject_type=subject_type,
            subject_id=subject_id,
            actor_type=ctx.actor_type.value,
            actor_id=ctx.actor_id,
            created_at=uuid7_time(event.id) or clock.now(),
            payload=_json(payload or {}),
        )
        after_commit(self.db, partial(_publish, message))
        await event_hooks.run(self.db, ctx, event)
        return event

    async def since(self, *, created_from: datetime, limit: int) -> list[DomainEvent]:
        """Events created at or after `created_from`, oldest first (SSE resume)."""
        stmt = (
            select(DomainEvent)
            .where(DomainEvent.created_at >= created_from)
            .order_by(DomainEvent.created_at, DomainEvent.id)
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def feed(
        self,
        *,
        subject_type: str | None,
        subject_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
        shipment_document_types: Sequence[str] = (),
    ) -> tuple[list[DomainEvent], str | None]:
        # Notifications are personal (they reach their recipient over the stream), not activity.
        stmt = select(DomainEvent).where(DomainEvent.type.not_like("notification.%"))
        if shipment_document_types and subject_type == "shipment" and subject_id:
            # Keep both event sources in one tenant-scoped, chronologically paged query.
            stmt = stmt.where(
                or_(
                    and_(
                        DomainEvent.subject_type == subject_type,
                        DomainEvent.subject_id == subject_id,
                    ),
                    and_(
                        DomainEvent.subject_type == "document",
                        DomainEvent.type.in_(shipment_document_types),
                        DomainEvent.payload["shipment_id"].astext == str(subject_id),
                    ),
                )
            )
        else:
            if subject_type:
                stmt = stmt.where(DomainEvent.subject_type == subject_type)
            if subject_id:
                stmt = stmt.where(DomainEvent.subject_id == subject_id)
        return await self.page(
            stmt,
            sort=[DomainEvent.created_at, DomainEvent.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    # --- #80 documentation desk
    async def subjects_with(
        self,
        type: str,
        subject_type: str,
        subject_ids: Sequence[uuid.UUID],
        *,
        payload: Mapping[str, str],
    ) -> set[uuid.UUID]:
        """Which of these records have an event of `type` whose payload has these values
        (e.g. a desk handoff to Collections), however old."""
        if not subject_ids:
            return set()
        stmt = select(DomainEvent.subject_id).where(
            DomainEvent.type == type,
            DomainEvent.subject_type == subject_type,
            DomainEvent.subject_id.in_(list(subject_ids)),
            *(DomainEvent.payload[k].astext == v for k, v in payload.items()),
        )
        return {i for i in (await self.db.execute(stmt.distinct())).scalars() if i is not None}

    # --- end #80


def _json(payload: dict[str, Any]) -> dict[str, JsonValue]:
    """Event payloads are stored as jsonb, so they are JSON-shaped; coerce stragglers anyway."""
    value = to_jsonable_python(payload, fallback=str)
    return value if isinstance(value, dict) else {}
