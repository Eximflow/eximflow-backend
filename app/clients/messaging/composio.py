"""`MessagingSender` for `MESSAGING_PROVIDER=composio` (ADR 0040).

Adapts the outbox dispatcher's `OutboundMessage` (channel + addresses resolved from master data)
to the integrations module's channel adapters (`app.clients.channels`): it picks the tenant's
connected account for the channel and builds the `email.send` / `whatsapp.send` payload.

Composio's send tools take no idempotency key, so the idempotency contract of
`app.clients.messaging.base` is kept with a durable sent-key record (`SentKeyStore`):

1. claim the key in its own committed transaction *before* calling the provider;
2. call the provider;
3. record the receipt (or the refusal) in another committed transaction.

Attachments (our document ids) and WhatsApp template variables travel in the channel payload;
the channel adapter loads, stages and sends them (ADR 0108).

A repeated send with the same key returns the first receipt. If a previous call started but its
outcome was never recorded (the worker died mid-call, or the provider timed out after the request
left), the message may have been delivered: it is never re-sent automatically, the item fails as
`delivery_unconfirmed` and a person checks the sent folder.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import JsonValue

from app.clients.channels.base import EMAIL_SEND, WHATSAPP_SEND, SendError
from app.clients.channels.base import MessagingSender as ChannelSender
from app.clients.messaging.base import (
    ClaimState,
    ConnectionPicker,
    MessagingError,
    OutboundMessage,
    SendReceipt,
    SentKeyStore,
)
from app.core import channel_hold, clock
from app.core.constants import ActorType, Channel
from app.core.logging import get_logger
from app.core.message_constants import WHATSAPP_CAPTION_MAX
from app.core.tenancy import TenantContext

log = get_logger("messaging")

_KINDS: dict[Channel, str] = {Channel.EMAIL: EMAIL_SEND, Channel.WHATSAPP: WHATSAPP_SEND}


class ComposioOutboundSender:
    def __init__(
        self, channels: ChannelSender, connections: ConnectionPicker, keys: SentKeyStore
    ) -> None:
        self._channels = channels
        self._connections = connections
        self._keys = keys

    async def send(self, message: OutboundMessage, *, idempotency_key: str) -> SendReceipt:
        if channel_hold.blocked(message.channel):
            raise MessagingError("channel_disabled", retryable=False)
        kind = _KINDS.get(message.channel)
        if kind is None:
            raise MessagingError("channel_unsupported", retryable=False)
        if message.channel is Channel.WHATSAPP:
            _check_whatsapp(message)
        connection_id = await self._connections.for_channel(message.tenant_id, message.channel)
        if connection_id is None:
            raise MessagingError("no_connection", retryable=False)
        payload = _payload(message, connection_id)

        claim = await self._keys.claim(
            message.tenant_id, idempotency_key, channel=message.channel, now=clock.now()
        )
        match claim.state:
            case ClaimState.SENT:
                assert claim.provider_message_id is not None
                return SendReceipt(provider_message_id=claim.provider_message_id, duplicate=True)
            case ClaimState.IN_FLIGHT:
                raise MessagingError("send_in_progress", retryable=True)
            case ClaimState.UNCONFIRMED:
                raise MessagingError("delivery_unconfirmed", retryable=False)
            case ClaimState.NEW:
                pass

        ctx = TenantContext(tenant_id=message.tenant_id, actor_type=ActorType.SYSTEM)
        try:
            result = await self._channels.send(ctx, kind, payload, idempotency_key=idempotency_key)
        except SendError as exc:
            if exc.delivered_unknown:
                await self._unconfirmed(message, idempotency_key, str(exc))
                raise MessagingError("delivery_unconfirmed", retryable=False) from exc
            await self._keys.record_failed(
                message.tenant_id, idempotency_key, error=str(exc)[:500], unconfirmed=False
            )
            code = exc.code or ("provider_unavailable" if exc.retryable else "provider_rejected")
            raise MessagingError(code, retryable=exc.retryable) from exc
        except Exception as exc:
            # An unexpected failure after the claim: we can't tell whether anything left.
            await self._unconfirmed(message, idempotency_key, type(exc).__name__)
            raise MessagingError("delivery_unconfirmed", retryable=False) from exc

        message_id = await self._keys.record_sent(
            message.tenant_id,
            idempotency_key,
            provider=result.provider.value if result.provider else None,
            provider_message_id=result.provider_message_id,
            connection_id=connection_id,
            now=clock.now(),
        )
        return SendReceipt(provider_message_id=message_id)

    async def _unconfirmed(self, message: OutboundMessage, key: str, error: str) -> None:
        log.warning("outbound_delivery_unconfirmed", tenant_id=str(message.tenant_id), error=error)
        await self._keys.record_failed(message.tenant_id, key, error=error[:500], unconfirmed=True)


def _check_whatsapp(message: OutboundMessage) -> None:
    """What WhatsApp can't carry fails before anything is claimed (ADR 0096, 0108)."""
    if len(message.to) != 1:
        raise MessagingError("one_recipient_only", retryable=False)
    if not message.attachments:
        return
    if len(message.attachments) > 1:
        raise MessagingError("one_attachment_only", retryable=False)
    if message.whatsapp_template_name is not None:
        # A file is a free-form message: only inside the 24-hour window, never with a template.
        raise MessagingError("whatsapp_file_outside_window", retryable=False)
    if len(message.body) > WHATSAPP_CAPTION_MAX:
        raise MessagingError("caption_too_long", retryable=False)


def _payload(message: OutboundMessage, connection_id: object) -> Mapping[str, JsonValue]:
    """The channel adapter's payload. Its models validate it again (malformed = permanent)."""
    if message.channel is Channel.WHATSAPP:
        if message.whatsapp_template_name is not None:
            # Outside the 24-hour window only an approved template may be sent (Meta's
            # customer service window, verified 2026-12-01; ADR 0096), with its variables.
            return {
                "connection_id": str(connection_id),
                "to_number": message.to[0],
                "template_name": message.whatsapp_template_name,
                "language_code": message.whatsapp_language,
                "template_parameters": list(message.whatsapp_parameters),
            }
        text: dict[str, JsonValue] = {
            "connection_id": str(connection_id),
            "to_number": message.to[0],
            "text": message.body,
        }
        if message.attachments:
            text["document_id"] = str(message.attachments[0])
        return text
    payload: dict[str, JsonValue] = {
        "connection_id": str(connection_id),
        "to": list(message.to),
        "subject": message.subject or "",
        "body_text": message.body,
        "attachments": [str(d) for d in message.attachments],
    }
    if message.reply_thread_id and message.reply_connection_id == connection_id:
        payload["reply_to_thread_id"] = message.reply_thread_id
    return payload
