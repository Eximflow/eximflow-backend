"""Integrations screen: connect, sync and disconnect Gmail, Outlook and WhatsApp via Composio.

- Connect creates a Composio Connect Link (the person signs in at the provider) and a `pending`
  connection holding only Composio's account id (BUILD_PROMPT §12: never OAuth tokens).
- Sync checks pending connections; once Composio reports ACTIVE it turns the new-message trigger on.
- Disconnect stops ingestion at once (the row is marked `disconnected`, so webhooks for it are
  ignored) and revokes the Composio account through the outbox (hard rule 4), so a failed
  revocation is retried with backoff.

Connect/sync call Composio synchronously because the person is waiting for the sign-in link; they
send nothing to anyone (ADR 0035).
"""

from __future__ import annotations

import uuid

from app.clients.channels.base import INTEGRATION_DISCONNECT, ConnectionTarget
from app.clients.composio.base import (
    NEW_MESSAGE_TRIGGERS,
    ComposioClient,
    ComposioError,
    ComposioUnavailableError,
)
from app.core import channel_hold, clock, copy
from app.core.config import Settings
from app.core.constants import ActorType, AuditAction
from app.core.exceptions import BadRequestError, UpstreamUnavailableError
from app.core.integration_constants import ConnectionHealth, ConnectionStatus, IntegrationProvider
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.integration import IntegrationConnection
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.integration import IntegrationConnectionRepository
from app.repositories.reliability import OutboxRepository
from app.schemas.integration import ConnectionRead, ConnectStart, IntegrationsRead, ProviderStatus

log = get_logger("integrations")

SUBJECT = "integration_connection"
LIVE = (ConnectionStatus.PENDING.value, ConnectionStatus.ACTIVE.value, ConnectionStatus.ERROR.value)


class ProviderUnavailableError(UpstreamUnavailableError):
    """Composio couldn't be reached; the person can try again."""


class IntegrationService:
    def __init__(
        self,
        ctx: TenantContext,
        connections: IntegrationConnectionRepository,
        outbox: OutboxRepository,
        audit: AuditRepository,
        events: EventRepository,
        *,
        composio: ComposioClient,
        settings: Settings,
    ) -> None:
        self._ctx = ctx
        self._connections = connections
        self._outbox = outbox
        self._audit = audit
        self._events = events
        self._composio = composio
        self._settings = settings

    async def overview(self) -> IntegrationsRead:
        rows = await self._connections.list_all()
        providers = []
        for provider in IntegrationProvider:
            if channel_hold.blocked(provider):
                continue
            mine = [ConnectionRead.model_validate(c) for c in rows if c.provider == provider.value]
            providers.append(
                ProviderStatus(
                    provider=provider,
                    label=copy.INTEGRATIONS[provider.value],
                    description=copy.INTEGRATIONS[f"{provider.value}_description"],
                    available=provider.value in self._settings.composio_auth_configs,
                    connected=any(c.status is ConnectionStatus.ACTIVE for c in mine),
                    connections=mine,
                )
            )
        return IntegrationsRead(providers=providers)

    async def connect(self, provider: IntegrationProvider) -> ConnectStart:
        channel_hold.require_available(provider)
        auth_config = self._settings.composio_auth_configs.get(provider.value)
        if not auth_config:
            raise BadRequestError(copy.INTEGRATIONS["not_configured"])
        try:
            link = await self._composio.create_connect_link(
                user_id=str(self._ctx.tenant_id),
                auth_config_id=auth_config,
                callback_url=self._settings.composio_callback_url,
            )
        except ComposioError as exc:
            log.warning("composio_connect_failed", provider=provider.value, error=str(exc))
            raise ProviderUnavailableError(
                "We couldn't reach the connection service. Try again in a minute."
            ) from exc
        connection = await self._connections.add(
            IntegrationConnection(
                tenant_id=self._ctx.tenant_id,
                provider=provider.value,
                status=ConnectionStatus.PENDING.value,
                health=ConnectionHealth.UNKNOWN.value,
                composio_account_id=link.account_id,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=connection.id,
            summary=f"Started connecting {copy.INTEGRATIONS[provider.value]}",
        )
        return ConnectStart(
            connection_id=connection.id,
            provider=provider,
            status=ConnectionStatus.PENDING,
            redirect_url=link.redirect_url,
        )

    async def sync(self, provider: IntegrationProvider) -> IntegrationsRead:
        """Activate pending connections the person finished; flag broken ones."""
        channel_hold.require_available(provider)
        for connection in await self._connections.for_provider(
            provider.value, statuses=LIVE, lock=True
        ):
            if connection.composio_account_id is None:
                continue
            try:
                state = await self._composio.get_account(connection.composio_account_id)
            except ComposioUnavailableError as exc:
                raise ProviderUnavailableError(
                    "We couldn't reach the connection service. Try again in a minute."
                ) from exc
            except ComposioError:
                state = None
            now = clock.now()
            connection.last_sync_at = now
            if state is not None and state.active:
                await self._activate(connection, provider)
            elif state is None or state.broken:
                connection.status = ConnectionStatus.ERROR.value
                connection.health = ConnectionHealth.FAILING.value
                connection.last_error = "Access was revoked or expired. Reconnect this app."
                connection.error_count += 1
            connection.updated_by = self._ctx.actor_id
        await self._connections.flush()
        return await self.overview()

    async def _activate(
        self, connection: IntegrationConnection, provider: IntegrationProvider
    ) -> None:
        was_active = connection.status == ConnectionStatus.ACTIVE.value
        slug = NEW_MESSAGE_TRIGGERS[provider]
        if slug is not None and connection.composio_trigger_id is None:
            assert connection.composio_account_id is not None
            try:
                connection.composio_trigger_id = await self._composio.create_trigger(
                    slug=slug, account_id=connection.composio_account_id, config={}
                )
            except ComposioError as exc:
                connection.health = ConnectionHealth.DEGRADED.value
                connection.last_error = "Connected, but new messages aren't arriving yet."
                log.warning("composio_trigger_failed", provider=provider.value, error=str(exc))
                return
        connection.status = ConnectionStatus.ACTIVE.value
        connection.health = ConnectionHealth.OK.value
        connection.last_error = None
        if not was_active:
            connection.connected_at = clock.now()
            await self._audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=connection.id,
                summary=f"Connected {copy.INTEGRATIONS[provider.value]}",
            )
            await self._events.append(
                self._ctx,
                type="integration.connected",
                subject_type=SUBJECT,
                subject_id=connection.id,
                payload={"provider": provider.value},
            )

    async def disconnect(self, provider: IntegrationProvider) -> int:
        """Disconnect every live connection of `provider`; returns how many."""
        now = clock.now()
        count = 0
        for connection in await self._connections.for_provider(
            provider.value, statuses=LIVE, lock=True
        ):
            connection.status = ConnectionStatus.DISCONNECTED.value
            connection.health = ConnectionHealth.UNKNOWN.value
            connection.disconnected_at = now
            connection.updated_by = self._ctx.actor_id
            if connection.composio_account_id:
                await self._outbox.enqueue(
                    tenant_id=self._ctx.tenant_id,
                    kind=INTEGRATION_DISCONNECT,
                    payload={
                        "connection_id": str(connection.id),
                        "account_id": connection.composio_account_id,
                    },
                    idempotency_key=f"{INTEGRATION_DISCONNECT}:{connection.id}",
                    now=now,
                    subject_type=SUBJECT,
                    subject_id=connection.id,
                )
            await self._audit.record(
                self._ctx,
                action=AuditAction.DELETE,
                subject_type=SUBJECT,
                subject_id=connection.id,
                summary=f"Disconnected {copy.INTEGRATIONS[provider.value]}",
            )
            await self._events.append(
                self._ctx,
                type="integration.disconnected",
                subject_type=SUBJECT,
                subject_id=connection.id,
                payload={"provider": provider.value},
            )
            count += 1
        await self._connections.flush()
        return count


def connection_resolver(sessions: SessionMaker) -> _Resolver:
    """The `ConnectionResolver` the outbox dispatcher passes to `ComposioMessagingSender`."""
    return _Resolver(sessions)


class _Resolver:
    def __init__(self, sessions: SessionMaker) -> None:
        self._sessions = sessions

    async def __call__(
        self, ctx: TenantContext, connection_id: uuid.UUID
    ) -> ConnectionTarget | None:
        scoped = TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)
        async with tenant_session(scoped, self._sessions) as s:
            connection = await IntegrationConnectionRepository(s).get(connection_id)
            if connection is None or connection.composio_account_id is None:
                return None
            return ConnectionTarget(
                provider=IntegrationProvider(connection.provider),
                account_id=connection.composio_account_id,
                active=connection.status == ConnectionStatus.ACTIVE.value,
                provider_account_ref=connection.provider_account_ref,
            )
