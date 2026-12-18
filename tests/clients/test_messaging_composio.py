"""`MESSAGING_PROVIDER=composio`: the outbox's `OutboundMessage` through the channel adapters, with
the durable sent-key contract (ADR 0040). Hermetic: fake Composio, in-memory key store."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

import pytest

from app.clients.channels.base import AttachmentFile, ConnectionTarget
from app.clients.channels.composio import ComposioMessagingSender
from app.clients.composio.base import (
    ComposioRejectedError,
    ComposioUnavailableError,
    ToolResult,
    Tools,
)
from app.clients.composio.fake import FakeComposioClient
from app.clients.messaging.base import (
    ClaimState,
    MessagingError,
    OutboundMessage,
    SendClaim,
)
from app.clients.messaging.composio import ComposioOutboundSender
from app.clients.messaging.factory import build_action_senders, build_messaging_sender
from app.clients.messaging.fake import FakeMessagingSender
from app.core.config import Settings
from app.core.constants import AppEnv, Channel
from app.core.integration_constants import IntegrationProvider
from app.core.tenancy import TenantContext

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

TENANT = uuid.uuid4()
CONN = uuid.uuid4()


@dataclass
class Record:
    status: str
    provider_message_id: str | None = None
    error: str | None = None


@dataclass
class MemoryKeys:
    """Same states as `SentKeyService` (ADR 0040), in memory."""

    records: dict[str, Record] = field(default_factory=dict)

    async def claim(
        self, tenant_id: uuid.UUID, idempotency_key: str, *, channel: Channel, now: datetime
    ) -> SendClaim:
        rec = self.records.get(idempotency_key)
        if rec is None or rec.status == "failed":
            self.records[idempotency_key] = Record("sending")
            return SendClaim(state=ClaimState.NEW)
        if rec.status == "sent":
            return SendClaim(state=ClaimState.SENT, provider_message_id=rec.provider_message_id)
        if rec.status == "sending":
            return SendClaim(state=ClaimState.IN_FLIGHT)
        return SendClaim(state=ClaimState.UNCONFIRMED)

    async def record_sent(
        self,
        tenant_id: uuid.UUID,
        idempotency_key: str,
        *,
        provider: str | None,
        provider_message_id: str | None,
        connection_id: uuid.UUID | None,
        now: datetime,
    ) -> str:
        message_id = provider_message_id or f"{provider}:synthetic"
        self.records[idempotency_key] = Record("sent", message_id)
        return message_id

    async def record_failed(
        self, tenant_id: uuid.UUID, idempotency_key: str, *, error: str, unconfirmed: bool
    ) -> None:
        self.records[idempotency_key] = Record(
            "unconfirmed" if unconfirmed else "failed", None, error
        )


@dataclass
class Picker:
    connection: uuid.UUID | None = CONN
    asked: list[Channel] = field(default_factory=list)

    async def for_channel(self, tenant_id: uuid.UUID, channel: Channel) -> uuid.UUID | None:
        self.asked.append(channel)
        return self.connection


PDF = AttachmentFile(uuid.uuid4(), "INV-0418.pdf", "application/pdf", b"%PDF-1.7 invoice")
SHEET = AttachmentFile(
    uuid.uuid4(),
    "PL-0418.xlsx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    b"PK sheet",
)


async def load(ctx: TenantContext, document_id: uuid.UUID) -> AttachmentFile | None:
    return {PDF.document_id: PDF, SHEET.document_id: SHEET}.get(document_id)


def rig(
    provider: IntegrationProvider = IntegrationProvider.GMAIL,
    *,
    connection: uuid.UUID | None = CONN,
    ref: str | None = None,
) -> tuple[ComposioOutboundSender, FakeComposioClient, MemoryKeys]:
    fake = FakeComposioClient()

    async def resolve(ctx: TenantContext, connection_id: uuid.UUID) -> ConnectionTarget:
        return ConnectionTarget(provider, "ca_1", True, ref)

    keys = MemoryKeys()
    return (
        ComposioOutboundSender(
            ComposioMessagingSender(fake, resolve, load), Picker(connection), keys
        ),
        fake,
        keys,
    )


def message(channel: Channel = Channel.EMAIL, **kw: object) -> OutboundMessage:
    data: dict[str, object] = {
        "tenant_id": TENANT,
        "channel": channel,
        "to": ("anna@rhein-chemie.example",) if channel is Channel.EMAIL else ("+4915100000001",),
        "subject": "EXP-0418: please correct the BL draft",
        "body": "Please correct the HS code.",
    }
    data.update(kw)
    return OutboundMessage.model_validate(data)


async def test_email_goes_out_through_gmail_and_the_receipt_is_recorded() -> None:
    sender, fake, keys = rig()
    receipt = await sender.send(message(), idempotency_key="approval:1")
    assert receipt.provider_message_id == "msg_1"
    assert receipt.duplicate is False
    [call] = fake.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
    assert call.arguments["recipient_email"] == "anna@rhein-chemie.example"
    assert call.arguments["subject"] == "EXP-0418: please correct the BL draft"
    assert keys.records["approval:1"] == Record("sent", "msg_1")


async def test_a_repeated_key_returns_the_first_receipt_and_sends_nothing() -> None:
    sender, fake, _ = rig()
    first = await sender.send(message(), idempotency_key="approval:1")
    again = await sender.send(message(), idempotency_key="approval:1")
    assert again.provider_message_id == first.provider_message_id
    assert again.duplicate is True
    assert len(fake.executed) == 1


async def test_whatsapp_text_goes_to_the_one_number() -> None:
    sender, fake, _ = rig(IntegrationProvider.WHATSAPP, ref="pn_123")
    fake.push(
        Tools.WHATSAPP_SEND_MESSAGE,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.1"}]}),
    )
    receipt = await sender.send(message(Channel.WHATSAPP), idempotency_key="k")
    assert receipt.provider_message_id == "wamid.1"
    assert fake.executed[0].arguments["to_number"] == "4915100000001"


async def test_outlook_without_a_message_id_gets_a_stable_reference() -> None:
    sender, fake, _ = rig(IntegrationProvider.OUTLOOK)
    fake.push(Tools.OUTLOOK_SEND_EMAIL, ToolResult(successful=True, data={}))
    receipt = await sender.send(message(), idempotency_key="k")
    assert receipt.provider_message_id == "outlook:synthetic"


@pytest.mark.parametrize(
    ("msg", "code"),
    [
        (message(Channel.PHONE), "channel_unsupported"),
        (message(Channel.WHATSAPP, to=("+4915100000001", "+4915100000002")), "one_recipient_only"),
        (
            message(Channel.WHATSAPP, attachments=(PDF.document_id, SHEET.document_id)),
            "one_attachment_only",
        ),
        (
            message(
                Channel.WHATSAPP,
                attachments=(PDF.document_id,),
                whatsapp_template_name="shipment_booked",
                whatsapp_language="en",
            ),
            "whatsapp_file_outside_window",
        ),
        (
            message(Channel.WHATSAPP, attachments=(PDF.document_id,), body="x" * 1025),
            "caption_too_long",
        ),
    ],
)
async def test_messages_it_cannot_carry_fail_permanently_before_anything_is_claimed(
    msg: OutboundMessage, code: str
) -> None:
    sender, fake, keys = rig()
    with pytest.raises(MessagingError) as err:
        await sender.send(msg, idempotency_key="k")
    assert (err.value.code, err.value.retryable) == (code, False)
    assert fake.executed == []
    assert keys.records == {}


async def test_no_connected_account_fails_permanently() -> None:
    sender, fake, keys = rig(connection=None)
    assert fake.executed == []
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("no_connection", False)
    assert keys.records == {}


async def test_in_flight_key_is_retried_later_without_sending() -> None:
    sender, fake, keys = rig()
    keys.records["k"] = Record("sending")
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("send_in_progress", True)
    assert fake.executed == []


async def test_unconfirmed_key_is_never_sent_again() -> None:
    sender, fake, keys = rig()
    keys.records["k"] = Record("unconfirmed")
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("delivery_unconfirmed", False)
    assert fake.executed == []


async def test_a_provider_refusal_releases_the_key_and_fails_permanently() -> None:
    sender, fake, keys = rig()
    fake.push(Tools.GMAIL_SEND_EMAIL, ComposioRejectedError("400"))
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("provider_rejected", False)
    assert keys.records["k"].status == "failed"


async def test_rate_limited_is_retryable_and_the_retry_sends() -> None:
    sender, fake, keys = rig()
    fake.push(Tools.GMAIL_SEND_EMAIL, ComposioUnavailableError("429", not_sent=True))
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("provider_unavailable", True)
    assert keys.records["k"].status == "failed"
    receipt = await sender.send(message(), idempotency_key="k")
    assert receipt.duplicate is False
    assert keys.records["k"].status == "sent"


async def test_a_timeout_may_have_delivered_so_the_key_is_blocked() -> None:
    sender, fake, keys = rig()
    fake.push(Tools.GMAIL_SEND_EMAIL, ComposioUnavailableError("timeout"))
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("delivery_unconfirmed", False)
    assert keys.records["k"].status == "unconfirmed"
    with pytest.raises(MessagingError):
        await sender.send(message(), idempotency_key="k")
    assert len(fake.executed) == 1


async def test_an_unexpected_adapter_failure_blocks_the_key() -> None:
    sender, fake, keys = rig()
    fake.push(Tools.GMAIL_SEND_EMAIL, RuntimeError("bug"))
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert err.value.code == "delivery_unconfirmed"
    assert keys.records["k"] == Record("unconfirmed", None, "RuntimeError")


async def test_an_unsuccessful_tool_result_is_a_refusal() -> None:
    sender, fake, keys = rig()
    fake.push(Tools.GMAIL_SEND_EMAIL, ToolResult(successful=False, data={}, error="bad"))
    with pytest.raises(MessagingError) as err:
        await sender.send(message(), idempotency_key="k")
    assert err.value.code == "provider_rejected"
    assert keys.records["k"].status == "failed"


# ---------------------------------------------------------------- factory


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type,call-arg]


def test_factory_builds_the_composio_sender_and_its_action_senders() -> None:
    settings = _settings(
        app_env=AppEnv.TEST,
        messaging_provider="composio",
        composio_provider="fake",
        mailer_provider="none",
    )
    sender = build_messaging_sender(settings, sessions=object())  # type: ignore[arg-type]
    assert isinstance(sender, ComposioOutboundSender)
    actions = build_action_senders(settings, sessions=object())  # type: ignore[arg-type]
    # Plus the auth provider's invitation kinds (fake directory in test, ADR 0077).
    assert set(actions) == {"integration.disconnect", *ALWAYS_KINDS}
    assert isinstance(actions["integration.disconnect"], ComposioMessagingSender)


AUTH_KINDS = {
    "auth.invitation.create",
    "auth.invitation.revoke",
    "auth.membership.remove",
    "auth.external_invitation.create",
    "auth.external_invitation.revoke",
}
# Webhook deliveries (ADR 0147) are always wired, whatever the messaging provider.
ALWAYS_KINDS = {*AUTH_KINDS, "webhook.deliver"}


def test_factory_with_the_fake_sender_has_only_the_auth_action_senders() -> None:
    settings = _settings(app_env=AppEnv.TEST, messaging_provider="fake", mailer_provider="none")
    assert isinstance(build_messaging_sender(settings), FakeMessagingSender)
    assert set(build_action_senders(settings)) == ALWAYS_KINDS


def test_factory_adds_the_notification_email_sender_when_a_mailer_is_set() -> None:
    settings = _settings(app_env=AppEnv.TEST, messaging_provider="fake", mailer_provider="fake")
    assert set(build_action_senders(settings)) == {
        "notification.email",
        "support.email",
        "operator.email",
        *ALWAYS_KINDS,
    }


# ---------------------------------------------------------------- a person's own sends (ADR 0096)


async def test_whatsapp_outside_the_window_sends_the_approved_template() -> None:
    sender, fake, _ = rig(IntegrationProvider.WHATSAPP, ref="pn_123")
    fake.push(
        Tools.WHATSAPP_SEND_TEMPLATE,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.2"}]}),
    )
    msg = message(
        Channel.WHATSAPP, whatsapp_template_name="shipment_booked", whatsapp_language="en"
    )
    receipt = await sender.send(msg, idempotency_key="k")
    assert receipt.provider_message_id == "wamid.2"
    [call] = fake.executed
    assert call.slug == Tools.WHATSAPP_SEND_TEMPLATE
    assert call.arguments["template_name"] == "shipment_booked"
    assert call.arguments["language_code"] == "en"
    assert "text" not in call.arguments


async def test_a_template_with_variables_sends_them_in_order() -> None:
    sender, fake, keys = rig(IntegrationProvider.WHATSAPP, ref="pn_123")
    msg = message(
        Channel.WHATSAPP,
        whatsapp_template_name="shipment_booked",
        whatsapp_language="en",
        whatsapp_parameters=("EXP-0418", "MSC ARIES"),
    )
    await sender.send(msg, idempotency_key="k")
    [call] = fake.executed
    assert call.arguments["components"] == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": "EXP-0418"},
                {"type": "text", "text": "MSC ARIES"},
            ],
        }
    ]
    assert keys.records["k"].status == "sent"


# ---------------------------------------------------------------- attachments (ADR 0108)


async def test_email_attachments_are_staged_and_sent_with_the_message() -> None:
    sender, fake, keys = rig()
    msg = message(attachments=(PDF.document_id, SHEET.document_id))
    receipt = await sender.send(msg, idempotency_key="k")
    assert [s.content for s in fake.staged] == [PDF.content, SHEET.content]
    assert {s.tool_slug for s in fake.staged} == {Tools.GMAIL_SEND_EMAIL}
    [call] = fake.executed
    assert call.arguments["attachment"] == [s.file.as_argument() for s in fake.staged]
    assert keys.records["k"] == Record("sent", receipt.provider_message_id)


async def test_a_whatsapp_document_goes_as_one_media_message_with_its_caption() -> None:
    sender, fake, _ = rig(IntegrationProvider.WHATSAPP, ref="pn_123")
    fake.push(Tools.WHATSAPP_UPLOAD_MEDIA, ToolResult(successful=True, data={"id": "m-1"}))
    fake.push(
        Tools.WHATSAPP_SEND_MEDIA_BY_ID,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.5"}]}),
    )
    msg = message(Channel.WHATSAPP, attachments=(PDF.document_id,), body="Invoice attached")
    receipt = await sender.send(msg, idempotency_key="k")
    assert receipt.provider_message_id == "wamid.5"
    upload, send = fake.executed
    assert (upload.slug, send.slug) == (
        Tools.WHATSAPP_UPLOAD_MEDIA,
        Tools.WHATSAPP_SEND_MEDIA_BY_ID,
    )
    assert send.arguments["caption"] == "Invoice attached"
    assert send.arguments["to_number"] == "4915100000001"


async def test_attachments_too_large_fail_with_their_own_code_and_release_the_key() -> None:
    sender, fake, keys = rig(IntegrationProvider.OUTLOOK)
    big = AttachmentFile(uuid.uuid4(), "scan.pdf", "application/pdf", b"x" * (3 * 2**20 + 1))

    async def load_big(ctx: TenantContext, document_id: uuid.UUID) -> AttachmentFile:
        return big

    async def resolve(ctx: TenantContext, connection_id: uuid.UUID) -> ConnectionTarget:
        return ConnectionTarget(IntegrationProvider.OUTLOOK, "ca_1", True, None)

    sender = ComposioOutboundSender(
        ComposioMessagingSender(fake, resolve, load_big), Picker(CONN), keys
    )
    with pytest.raises(MessagingError) as err:
        await sender.send(message(attachments=(big.document_id,)), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("attachments_too_large", False)
    assert keys.records["k"].status == "failed"
    assert fake.executed == []


async def test_a_staging_outage_is_retried_and_the_retry_sends() -> None:
    sender, fake, keys = rig()
    fake.stage_failures.append(ComposioUnavailableError("presign 503", not_sent=True))
    msg = message(attachments=(PDF.document_id,))
    with pytest.raises(MessagingError) as err:
        await sender.send(msg, idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("provider_unavailable", True)
    assert keys.records["k"].status == "failed"  # never "unconfirmed": nothing left
    assert fake.executed == []
    receipt = await sender.send(msg, idempotency_key="k")
    assert receipt.duplicate is False
    assert len(fake.executed) == 1


async def test_a_missing_document_fails_visibly() -> None:
    sender, fake, keys = rig()
    with pytest.raises(MessagingError) as err:
        await sender.send(message(attachments=(uuid.uuid4(),)), idempotency_key="k")
    assert (err.value.code, err.value.retryable) == ("attachment_unavailable", False)
    assert keys.records["k"].status == "failed"
    assert fake.executed == []


async def test_a_reply_stays_in_its_gmail_thread_on_the_same_account() -> None:
    sender, fake, _ = rig()
    msg = message(reply_connection_id=CONN, reply_thread_id="18c1f0a")
    await sender.send(msg, idempotency_key="k")
    [call] = fake.executed
    assert call.slug == Tools.GMAIL_REPLY_TO_THREAD
    assert call.arguments["thread_id"] == "18c1f0a"


async def test_a_reply_from_another_account_is_a_new_email() -> None:
    sender, fake, _ = rig()
    msg = message(reply_connection_id=uuid.uuid4(), reply_thread_id="18c1f0a")
    await sender.send(msg, idempotency_key="k")
    [call] = fake.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
