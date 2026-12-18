"""Signed inbound webhooks: Composio (new email / WhatsApp message) and Clerk (users, orgs).

Every delivery is (1) signature-verified with a timestamp tolerance, else 401; (2) recorded in the
global `webhook_events` log under its message id with a row lock, so a replay (or a concurrent
duplicate) of an already handled event is a 200 no-op; (3) handled. The lock is held in the outer
transaction while the tenant work runs in its own tenant transaction, then the event is marked.

Composio events don't carry our tenant: it is resolved from the connected account through a
SECURITY DEFINER lookup that returns a tenant id only. The raw event is stored in the tenant's
object storage and only its key travels through the queue to the `ingest` task, so message
content never sits in Redis.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import JsonValue

from app.clients.queue.base import TaskQueue
from app.clients.storage.base import ObjectStorage
from app.core import channel_hold, clock
from app.core.config import Settings
from app.core.constants import ActorType, TaskQueueName
from app.core.exceptions import BadRequestError, UnauthorizedError
from app.core.integration_constants import (
    ConnectionHealth,
    ConnectionStatus,
    WebhookEventStatus,
    WebhookSource,
)
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.core.webhook_signing import (
    SignedWebhook,
    WebhookSignatureError,
    composio_key,
    svix_key,
    verify,
)
from app.db.session import SessionMaker, system_session, tenant_session
from app.repositories.integration import IntegrationConnectionRepository, WebhookEventRepository
from app.services.clerk_sync_service import ClerkSyncService
from app.services.inbound_parking import park_message, workspace_hold

log = get_logger("webhooks")

INGEST_TASK = "eximflow.ingest_message"
TRIGGER_MESSAGE = "composio.trigger.message"
HANDLED_STATUSES = frozenset(
    {WebhookEventStatus.ENQUEUED, WebhookEventStatus.PROCESSED, WebhookEventStatus.IGNORED}
)


@dataclass(frozen=True, slots=True)
class WebhookAck:
    status: str  # enqueued | processed | ignored | duplicate


def _header(headers: Mapping[str, str], name: str) -> str:
    return headers.get(name) or headers.get(name.title()) or ""


def _parse(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BadRequestError("The webhook body is not JSON.") from exc
    if not isinstance(data, dict):
        raise BadRequestError("The webhook body is not a JSON object.")
    return data


def composio_account_id(envelope: Mapping[str, Any]) -> str | None:
    """V3 `metadata.connected_account_id`; V2 `data.connection_id`; V1 top-level `connection_id`."""
    metadata = envelope.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("connected_account_id"), str):
        return str(metadata["connected_account_id"])
    data = envelope.get("data")
    if isinstance(data, dict) and isinstance(data.get("connection_id"), str):
        return str(data["connection_id"])
    value = envelope.get("connection_id")
    return value if isinstance(value, str) else None


def composio_trigger_slug(envelope: Mapping[str, Any]) -> str | None:
    metadata = envelope.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("trigger_slug"), str):
        return str(metadata["trigger_slug"])
    value = envelope.get("trigger_slug") or envelope.get("triggerName")
    return value if isinstance(value, str) else None


class WebhookService:
    def __init__(
        self,
        sessions: SessionMaker,
        *,
        settings: Settings,
        storage: ObjectStorage,
        queue: TaskQueue,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._storage = storage
        self._queue = queue

    # ---------------------------------------------------------------- verification

    def _verify(self, source: WebhookSource, body: bytes, headers: Mapping[str, str]) -> str:
        prefix = "svix" if source is WebhookSource.CLERK else "webhook"
        hook = SignedWebhook(
            message_id=_header(headers, f"{prefix}-id"),
            timestamp=_header(headers, f"{prefix}-timestamp"),
            signature=_header(headers, f"{prefix}-signature"),
            body=body,
        )
        secret = (
            self._settings.auth_webhook_secret
            if source is WebhookSource.CLERK
            else self._settings.composio_webhook_secret
        )
        try:
            if secret is None:
                raise WebhookSignatureError("no webhook secret configured")
            raw = secret.get_secret_value()
            key = svix_key(raw) if source is WebhookSource.CLERK else composio_key(raw)
            verify(hook, key=key, now=clock.now(), tolerance_s=self._settings.webhook_tolerance_s)
        except WebhookSignatureError as exc:
            log.warning("webhook_rejected", source=source.value, reason=str(exc))
            raise UnauthorizedError("Invalid webhook signature.") from exc
        return hook.message_id

    # ---------------------------------------------------------------- Composio

    async def composio(self, body: bytes, headers: Mapping[str, str]) -> WebhookAck:
        event_id = self._verify(WebhookSource.COMPOSIO, body, headers)
        envelope = _parse(body)
        event_type = str(envelope.get("type") or "")[:120] or None
        now = clock.now()
        async with system_session(self._sessions) as s:
            events = WebhookEventRepository(s)
            event, _ = await events.claim(
                source=WebhookSource.COMPOSIO.value,
                event_id=event_id,
                event_type=event_type,
                body_sha256=hashlib.sha256(body).hexdigest(),
                now=now,
            )
            if WebhookEventStatus(event.status) in HANDLED_STATUSES:
                return WebhookAck("duplicate")
            account_id = composio_account_id(envelope)
            tenant_id = (
                await IntegrationConnectionRepository(s).tenant_for_account(account_id)
                if account_id
                else None
            )
            if tenant_id is None:
                log.info("composio_event_unrouted", event_id=event_id, event_type=event_type)
                await events.finish(
                    event, WebhookEventStatus.IGNORED, now=now, error="unknown account"
                )
                return WebhookAck("ignored")
            assert account_id is not None
            ctx = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
            status = await self._route_composio(ctx, event_id, envelope, body, account_id)
            await events.finish(event, status, now=clock.now(), error=None)
            return WebhookAck(status.value)

    async def _route_composio(
        self,
        ctx: TenantContext,
        event_id: str,
        envelope: Mapping[str, Any],
        body: bytes,
        account_id: str,
    ) -> WebhookEventStatus:
        event_type = str(envelope.get("type") or "")
        async with tenant_session(ctx, self._sessions) as s:
            connections = IntegrationConnectionRepository(s)
            connection = await connections.get_by_account(account_id, lock=True)
            if connection is None or connection.status == ConnectionStatus.DISCONNECTED.value:
                return WebhookEventStatus.IGNORED
            if channel_hold.blocked(connection.provider):
                return WebhookEventStatus.IGNORED
            now = clock.now()
            # TODO(verify): the exact type string of Composio's connection-expiry events; the docs
            # say they arrive at the same URL but name only `composio.trigger.message`.
            if "connected_account" in event_type and "expire" in event_type:
                connection.status = ConnectionStatus.ERROR.value
                connection.health = ConnectionHealth.FAILING.value
                connection.last_error = "The connection expired. Reconnect to keep receiving mail."
                connection.error_count += 1
                await connections.flush()
                return WebhookEventStatus.PROCESSED
            if event_type and event_type != TRIGGER_MESSAGE:
                return WebhookEventStatus.IGNORED
            connection.last_event_at = now
            connection.health = ConnectionHealth.OK.value
            provider, connection_id = connection.provider, connection.id
            await connections.flush()
            # --- #730 platform holds (ADR 0761): read in the workspace's own transaction.
            hold = await workspace_hold(s, ctx.tenant_id)
        key = f"webhooks/composio/{hashlib.sha256(event_id.encode()).hexdigest()[:40]}.json"
        await self._storage.put(ctx, key, body, "application/json")
        payload: dict[str, JsonValue] = {
            "event_key": key,
            "connection_id": str(connection_id),
            "provider": provider,
            "trigger_slug": composio_trigger_slug(envelope),
            "webhook_event_id": event_id,
        }
        if hold is not None:  # accept and park: ingested after the hold is released
            async with tenant_session(ctx, self._sessions) as s:
                await park_message(
                    s, ctx, connection_id=connection_id, payload=payload, webhook_event_id=event_id
                )
            log.info("composio_event_parked", event_id=event_id)
            return WebhookEventStatus.ENQUEUED
        await self._queue.enqueue(INGEST_TASK, ctx, payload, queue=TaskQueueName.INGEST)
        return WebhookEventStatus.ENQUEUED

    # ---------------------------------------------------------------- Clerk

    async def clerk(self, body: bytes, headers: Mapping[str, str]) -> WebhookAck:
        event_id = self._verify(WebhookSource.CLERK, body, headers)
        envelope = _parse(body)
        event_type = str(envelope.get("type") or "")[:120] or None
        now = clock.now()
        async with system_session(self._sessions) as s:
            events = WebhookEventRepository(s)
            event, _ = await events.claim(
                source=WebhookSource.CLERK.value,
                event_id=event_id,
                event_type=event_type,
                body_sha256=hashlib.sha256(body).hexdigest(),
                now=now,
            )
            if WebhookEventStatus(event.status) in HANDLED_STATUSES:
                return WebhookAck("duplicate")
            data = envelope.get("data")
            handled = await ClerkSyncService(self._sessions, self._settings).handle(
                event_type or "", data if isinstance(data, dict) else {}
            )
            status = WebhookEventStatus.PROCESSED if handled else WebhookEventStatus.IGNORED
            await events.finish(event, status, now=clock.now(), error=None)
            return WebhookAck(status.value)
