"""Composio port: fake, factory, SDK adapter error mapping, and the outbox `MessagingSender`."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.clients.channels.base import (
    EMAIL_SEND,
    INTEGRATION_DISCONNECT,
    WHATSAPP_SEND,
    AttachmentFile,
    ConnectionTarget,
    OutboundEmail,
    OutboundWhatsApp,
    SendError,
)
from app.clients.channels.composio import (
    GMAIL_ATTACHMENT_BYTES,
    OUTLOOK_ATTACHMENT_BYTES,
    ComposioMessagingSender,
    _message_id,
)
from app.clients.composio.base import (
    AccountState,
    ComposioRejectedError,
    ComposioUnavailableError,
    ToolResult,
    Tools,
)
from app.clients.composio.fake import FakeComposioClient
from app.core.config import Settings
from app.core.constants import AppEnv
from app.core.exceptions import ConfigError
from app.core.integration_constants import IntegrationProvider
from app.core.tenancy import TenantContext

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

CONN = uuid.uuid4()


class Resolver:
    def __init__(self, target: ConnectionTarget | None) -> None:
        self.target = target
        self.calls: list[uuid.UUID] = []

    async def __call__(
        self, ctx: TenantContext, connection_id: uuid.UUID
    ) -> ConnectionTarget | None:
        self.calls.append(connection_id)
        return self.target


class Documents:
    """`AttachmentLoader` over an in-memory set of documents."""

    def __init__(self, *files: AttachmentFile, error: Exception | None = None) -> None:
        self.files = {f.document_id: f for f in files}
        self.error = error
        self.loaded: list[uuid.UUID] = []

    async def __call__(self, ctx: TenantContext, document_id: uuid.UUID) -> AttachmentFile | None:
        self.loaded.append(document_id)
        if self.error is not None:
            raise self.error
        return self.files.get(document_id)


def doc(
    name: str = "INV-0418.pdf", mime: str = "application/pdf", size: int = 64
) -> AttachmentFile:
    return AttachmentFile(uuid.uuid4(), name, mime, b"%PDF" + b"x" * (size - 4))


def sender(
    provider: IntegrationProvider = IntegrationProvider.GMAIL,
    *,
    active: bool = True,
    ref: str | None = None,
    composio: FakeComposioClient | None = None,
    documents: Documents | None = None,
) -> tuple[ComposioMessagingSender, FakeComposioClient]:
    fake = composio or FakeComposioClient()
    target = ConnectionTarget(provider, "ca_1", active, ref)
    return ComposioMessagingSender(fake, Resolver(target), documents), fake


def email(**kw: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "connection_id": str(CONN),
        "to": ["anna@rhein-chemie.example", "ops@rhein-chemie.example"],
        "cc": ["cc@meridian.example"],
        "subject": "BL draft corrections",
        "body_text": "Please correct the consignee.",
    }
    body.update(kw)
    return body


# ---------------------------------------------------------------- fake client


async def test_fake_connect_activate_trigger_delete() -> None:
    fake = FakeComposioClient()
    link = await fake.create_connect_link(user_id="t1", auth_config_id="ac_1", callback_url=None)
    assert link.redirect_url is not None
    assert (await fake.get_account(link.account_id)).status == "INITIATED"
    fake.activate(link.account_id)
    assert (await fake.get_account(link.account_id)).active
    trigger = await fake.create_trigger(
        slug="GMAIL_NEW_GMAIL_MESSAGE", account_id=link.account_id, config={}
    )
    assert fake.triggers[trigger] == ("GMAIL_NEW_GMAIL_MESSAGE", link.account_id)
    await fake.delete_account(link.account_id)
    with pytest.raises(ComposioRejectedError):
        await fake.get_account(link.account_id)
    with pytest.raises(ComposioRejectedError):
        await fake.create_trigger(slug="x", account_id="nope", config={})


def test_account_state_flags() -> None:
    assert AccountState(account_id="a", status="ACTIVE").active
    assert AccountState(account_id="a", status="EXPIRED").broken
    assert not AccountState(account_id="a", status="INITIATED").broken


# ---------------------------------------------------------------- factory


def test_factory_uses_the_fake_without_a_key_in_test(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.clients.composio import factory

    monkeypatch.setattr(
        factory, "get_settings", lambda: Settings(_env_file=None, app_env=AppEnv.TEST)
    )  # type: ignore[call-arg]
    factory.get_composio.cache_clear()
    try:
        assert isinstance(factory.get_composio(), FakeComposioClient)
    finally:
        factory.get_composio.cache_clear()


def test_factory_refuses_fakes_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.clients.composio import factory

    prod = Settings(_env_file=None, app_env=AppEnv.PRODUCTION, composio_provider="fake")  # type: ignore[call-arg]
    monkeypatch.setattr(factory, "get_settings", lambda: prod)
    factory.get_composio.cache_clear()
    try:
        with pytest.raises(ConfigError):
            factory.get_composio()
    finally:
        factory.get_composio.cache_clear()


def test_sdk_errors_map_to_retryable_or_permanent() -> None:
    import httpx
    from composio_client import APIConnectionError, APIStatusError, RateLimitError

    from app.clients.composio.composio import _map_error

    request = httpx.Request("POST", "https://backend.composio.dev/x")
    assert isinstance(_map_error(APIConnectionError(request=request)), ComposioUnavailableError)
    limited = RateLimitError("slow", response=httpx.Response(429, request=request), body=None)
    assert isinstance(_map_error(limited), ComposioUnavailableError)
    bad = APIStatusError("bad", response=httpx.Response(400, request=request), body=None)
    mapped = _map_error(bad)
    assert isinstance(mapped, ComposioRejectedError)
    assert "400" in str(mapped)
    assert isinstance(_map_error(ValueError("x")), ComposioRejectedError)
    assert isinstance(_map_error(TimeoutError()), ComposioUnavailableError)


# ---------------------------------------------------------------- sender


def test_sender_declares_its_kinds() -> None:
    s, _ = sender()
    assert s.kinds == {EMAIL_SEND, WHATSAPP_SEND, INTEGRATION_DISCONNECT}


async def test_gmail_send(tenant_a: TenantContext) -> None:
    s, fake = sender()
    fake.push(Tools.GMAIL_SEND_EMAIL, ToolResult(successful=True, data={"id": "gm-1"}))
    result = await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k1")
    assert (result.provider, result.provider_message_id) == (IntegrationProvider.GMAIL, "gm-1")
    (call,) = fake.executed
    assert call.slug == Tools.GMAIL_SEND_EMAIL
    assert call.account_id == "ca_1"
    assert call.arguments["recipient_email"] == "anna@rhein-chemie.example"
    assert call.arguments["extra_recipients"] == ["ops@rhein-chemie.example"]
    assert call.arguments["is_html"] is False


async def test_gmail_reply_in_thread_with_html(tenant_a: TenantContext) -> None:
    s, fake = sender()
    await s.send(
        tenant_a,
        EMAIL_SEND,
        email(reply_to_thread_id="thr-9", body_html="<p>Hi</p>"),
        idempotency_key="k",
    )
    call = fake.executed[0]
    assert call.slug == Tools.GMAIL_REPLY_TO_THREAD
    assert call.arguments["thread_id"] == "thr-9"
    assert call.arguments["message_body"] == "<p>Hi</p>"
    assert call.arguments["is_html"] is True


async def test_outlook_send_has_no_message_id(tenant_a: TenantContext) -> None:
    s, fake = sender(IntegrationProvider.OUTLOOK)
    fake.push(Tools.OUTLOOK_SEND_EMAIL, ToolResult(successful=True, data={}))
    result = await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    assert result.provider_message_id is None
    assert fake.executed[0].slug == Tools.OUTLOOK_SEND_EMAIL


async def test_outlook_send_names_every_recipient(tenant_a: TenantContext) -> None:
    s, fake = sender(IntegrationProvider.OUTLOOK)
    await s.send(tenant_a, EMAIL_SEND, email(bcc=["audit@meridian.example"]), idempotency_key="k")
    [call] = fake.executed
    assert call.arguments == {
        "to": "anna@rhein-chemie.example,ops@rhein-chemie.example",
        "subject": "BL draft corrections",
        "body": "Please correct the consignee.",
        "is_html": False,
        "cc_emails": ["cc@meridian.example"],
        "bcc_emails": ["audit@meridian.example"],
        "save_to_sent_items": True,
    }


async def test_an_outlook_reply_is_a_new_message_to_our_recipients(
    tenant_a: TenantContext,
) -> None:
    """OUTLOOK_REPLY_EMAIL would answer whoever the inbound message names (hard rule 3)."""
    s, fake = sender(IntegrationProvider.OUTLOOK)
    await s.send(tenant_a, EMAIL_SEND, email(reply_to_thread_id="conv-1"), idempotency_key="k")
    [call] = fake.executed
    assert call.slug == Tools.OUTLOOK_SEND_EMAIL
    assert "conv-1" not in str(call.arguments)
    assert call.arguments["to"] == "anna@rhein-chemie.example,ops@rhein-chemie.example"


@pytest.mark.parametrize(
    "address", ["a,b@rhein-chemie.example", "a;b@rhein-chemie.example", "<a@x.example>"]
)
def test_an_address_with_separators_is_not_an_address(address: str) -> None:
    with pytest.raises(ValueError, match="validation error"):
        OutboundEmail.model_validate(email(to=[address]))


# ---------------------------------------------------------------- email attachments (ADR 0108)


@pytest.mark.parametrize(
    ("provider", "thread", "slug"),
    [
        (IntegrationProvider.GMAIL, None, Tools.GMAIL_SEND_EMAIL),
        (IntegrationProvider.GMAIL, "thr-9", Tools.GMAIL_REPLY_TO_THREAD),
        (IntegrationProvider.OUTLOOK, None, Tools.OUTLOOK_SEND_EMAIL),
    ],
)
async def test_attachments_are_staged_for_the_tool_that_sends_them(
    tenant_a: TenantContext, provider: IntegrationProvider, thread: str | None, slug: str
) -> None:
    pdf, sheet = doc(), doc("PL.xlsx", "application/vnd.ms-excel; charset=binary")
    s, fake = sender(provider, documents=Documents(pdf, sheet))
    payload = email(attachments=[str(pdf.document_id), str(sheet.document_id)])
    if thread:
        payload["reply_to_thread_id"] = thread
    await s.send(tenant_a, EMAIL_SEND, payload, idempotency_key="k")
    assert [(st.tool_slug, st.content) for st in fake.staged] == [
        (slug, pdf.content),
        (slug, sheet.content),
    ]
    assert fake.staged[1].file.mimetype == "application/vnd.ms-excel"
    [call] = fake.executed
    assert call.slug == slug
    assert call.arguments["attachment"] == [st.file.as_argument() for st in fake.staged]


async def test_no_attachment_argument_without_attachments(tenant_a: TenantContext) -> None:
    s, fake = sender(documents=Documents())
    await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    assert "attachment" not in fake.executed[0].arguments
    assert fake.staged == []


@pytest.mark.parametrize(
    ("provider", "limit"),
    [
        (IntegrationProvider.GMAIL, GMAIL_ATTACHMENT_BYTES),
        (IntegrationProvider.OUTLOOK, OUTLOOK_ATTACHMENT_BYTES),
    ],
)
async def test_attachments_over_the_accounts_limit_are_refused_before_anything_leaves(
    tenant_a: TenantContext, provider: IntegrationProvider, limit: int
) -> None:
    half = doc(size=limit // 2 + 1)
    other = doc(size=limit // 2 + 1)
    s, fake = sender(provider, documents=Documents(half, other))
    payload = email(attachments=[str(half.document_id), str(other.document_id)])
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, EMAIL_SEND, payload, idempotency_key="k")
    assert (exc.value.code, exc.value.retryable, exc.value.delivered_unknown) == (
        "attachments_too_large",
        False,
        False,
    )
    assert fake.staged == []
    assert fake.executed == []


async def test_exactly_the_limit_is_allowed(tenant_a: TenantContext) -> None:
    file = doc(size=OUTLOOK_ATTACHMENT_BYTES)
    s, fake = sender(IntegrationProvider.OUTLOOK, documents=Documents(file))
    await s.send(
        tenant_a, EMAIL_SEND, email(attachments=[str(file.document_id)]), idempotency_key="k"
    )
    assert len(fake.executed) == 1


@pytest.mark.parametrize(
    ("documents", "retryable"),
    [
        (Documents(), False),  # gone (archived, deleted or changed)
        (Documents(error=OSError("storage down")), True),
        (None, False),  # no loader wired
    ],
)
async def test_an_unreadable_attachment_sends_nothing(
    tenant_a: TenantContext, documents: Documents | None, retryable: bool
) -> None:
    s, fake = sender(documents=documents)
    with pytest.raises(SendError) as exc:
        await s.send(
            tenant_a, EMAIL_SEND, email(attachments=[str(uuid.uuid4())]), idempotency_key="k"
        )
    assert exc.value.code == "attachment_unavailable"
    assert exc.value.retryable is retryable
    assert exc.value.delivered_unknown is False
    assert fake.executed == []


@pytest.mark.parametrize(
    ("failure", "retryable"),
    [
        (ComposioUnavailableError("presign 503", not_sent=True), True),
        (ComposioUnavailableError("upload timeout"), True),
        (ComposioRejectedError("upload 403"), False),
    ],
)
async def test_a_staging_failure_is_never_a_send(
    tenant_a: TenantContext, failure: Exception, retryable: bool
) -> None:
    file = doc()
    s, fake = sender(documents=Documents(file))
    fake.stage_failures.append(failure)
    with pytest.raises(SendError) as exc:
        await s.send(
            tenant_a, EMAIL_SEND, email(attachments=[str(file.document_id)]), idempotency_key="k"
        )
    assert exc.value.retryable is retryable
    assert exc.value.delivered_unknown is False
    assert fake.executed == []


async def test_a_mimetype_without_a_slash_is_sent_as_binary(tenant_a: TenantContext) -> None:
    file = doc("scan", "pdf")
    s, fake = sender(documents=Documents(file))
    await s.send(
        tenant_a, EMAIL_SEND, email(attachments=[str(file.document_id)]), idempotency_key="k"
    )
    assert fake.staged[0].file.mimetype == "application/octet-stream"


async def test_whatsapp_text_and_template(tenant_a: TenantContext) -> None:
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1")
    fake.push(
        Tools.WHATSAPP_SEND_MESSAGE,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.1"}]}),
    )
    text = {"connection_id": str(CONN), "to_number": "+971501234567", "text": "Docs sent"}
    result = await s.send(tenant_a, WHATSAPP_SEND, text, idempotency_key="k")
    assert result.provider_message_id == "wamid.1"
    assert fake.executed[0].arguments == {
        "phone_number_id": "pn-1",
        "to_number": "971501234567",
        "text": "Docs sent",
    }
    template = {
        "connection_id": str(CONN),
        "to_number": "+971501234567",
        "template_name": "payment_reminder",
        "language_code": "en",
    }
    await s.send(tenant_a, WHATSAPP_SEND, template, idempotency_key="k2")
    assert fake.executed[1].slug == Tools.WHATSAPP_SEND_TEMPLATE
    assert fake.executed[1].arguments["template_name"] == "payment_reminder"


async def test_whatsapp_template_variables_are_body_components(tenant_a: TenantContext) -> None:
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1")
    template = {
        "connection_id": str(CONN),
        "to_number": "+971501234567",
        "template_name": "payment_reminder",
        "language_code": "en_US",
        "template_parameters": ["Rhein Chemie", "INV-0418", "USD 12,400.00"],
    }
    await s.send(tenant_a, WHATSAPP_SEND, template, idempotency_key="k")
    [call] = fake.executed
    assert call.slug == Tools.WHATSAPP_SEND_TEMPLATE
    assert call.arguments == {
        "phone_number_id": "pn-1",
        "to_number": "971501234567",
        "template_name": "payment_reminder",
        "language_code": "en_US",
        "components": [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": "Rhein Chemie"},
                    {"type": "text", "text": "INV-0418"},
                    {"type": "text", "text": "USD 12,400.00"},
                ],
            }
        ],
    }


def wa_doc(document: AttachmentFile, text: str | None = "BL copy attached") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "connection_id": str(CONN),
        "to_number": "+971501234567",
        "document_id": str(document.document_id),
    }
    if text is not None:
        payload["text"] = text
    return payload


async def test_whatsapp_document_is_uploaded_then_sent_by_media_id(
    tenant_a: TenantContext,
) -> None:
    file = doc("BL-HAM2412001.pdf")
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1", documents=Documents(file))
    fake.push(Tools.WHATSAPP_UPLOAD_MEDIA, ToolResult(successful=True, data={"id": "media-77"}))
    fake.push(
        Tools.WHATSAPP_SEND_MEDIA_BY_ID,
        ToolResult(successful=True, data={"messages": [{"id": "wamid.9"}]}),
    )
    result = await s.send(tenant_a, WHATSAPP_SEND, wa_doc(file), idempotency_key="k")
    assert result.provider_message_id == "wamid.9"
    [staged] = fake.staged
    assert (staged.tool_slug, staged.toolkit, staged.content) == (
        Tools.WHATSAPP_UPLOAD_MEDIA,
        "whatsapp",
        file.content,
    )
    upload, send = fake.executed
    assert upload.slug == Tools.WHATSAPP_UPLOAD_MEDIA
    assert upload.arguments == {
        "phone_number_id": "pn-1",
        "media_type": "document",
        "file_to_upload": staged.file.as_argument(),
    }
    assert send.slug == Tools.WHATSAPP_SEND_MEDIA_BY_ID
    assert send.arguments == {
        "phone_number_id": "pn-1",
        "to_number": "971501234567",
        "media_id": "media-77",
        "media_type": "document",
        "filename": "BL-HAM2412001.pdf",
        "caption": "BL copy attached",
    }


async def test_whatsapp_image_has_no_filename_and_may_have_no_caption(
    tenant_a: TenantContext,
) -> None:
    photo = doc("container-seal.jpg", "image/jpeg")
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1", documents=Documents(photo))
    fake.push(
        Tools.WHATSAPP_UPLOAD_MEDIA,
        ToolResult(successful=True, data={"response_data": {"id": "media-1"}}),
    )
    await s.send(tenant_a, WHATSAPP_SEND, wa_doc(photo, text=None), idempotency_key="k")
    send = fake.executed[1]
    assert send.arguments["media_type"] == "image"
    assert send.arguments["media_id"] == "media-1"
    assert "filename" not in send.arguments
    assert "caption" not in send.arguments


@pytest.mark.parametrize(
    ("file", "code"),
    [
        (doc("notes.txt", "text/plain"), "attachment_type_unsupported"),
        (
            doc("macro.xlsm", "application/vnd.ms-excel.sheet.macroenabled.12"),
            "attachment_type_unsupported",
        ),
        (doc("photo.png", "image/png", size=5 * 10**6 + 1), "attachments_too_large"),
    ],
)
async def test_whatsapp_refuses_files_it_cant_carry(
    tenant_a: TenantContext, file: AttachmentFile, code: str
) -> None:
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1", documents=Documents(file))
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, WHATSAPP_SEND, wa_doc(file), idempotency_key="k")
    assert (exc.value.code, exc.value.retryable) == (code, False)
    assert fake.staged == []
    assert fake.executed == []


@pytest.mark.parametrize(
    ("upload", "retryable"),
    [
        (ComposioUnavailableError("timeout"), True),
        (ComposioRejectedError("400"), False),
        (ToolResult(successful=False, data={}, error="bad media"), False),
        (ToolResult(successful=True, data={"nothing": "here"}), False),
    ],
)
async def test_a_failed_media_upload_reaches_nobody(
    tenant_a: TenantContext, upload: ToolResult | Exception, retryable: bool
) -> None:
    file = doc()
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1", documents=Documents(file))
    fake.push(Tools.WHATSAPP_UPLOAD_MEDIA, upload)
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, WHATSAPP_SEND, wa_doc(file), idempotency_key="k")
    assert exc.value.retryable is retryable
    assert exc.value.delivered_unknown is False
    assert [c.slug for c in fake.executed] == [Tools.WHATSAPP_UPLOAD_MEDIA]


async def test_a_timeout_on_the_media_send_may_have_delivered(tenant_a: TenantContext) -> None:
    file = doc()
    s, fake = sender(IntegrationProvider.WHATSAPP, ref="pn-1", documents=Documents(file))
    fake.push(Tools.WHATSAPP_SEND_MEDIA_BY_ID, ComposioUnavailableError("timeout"))
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, WHATSAPP_SEND, wa_doc(file), idempotency_key="k")
    assert exc.value.delivered_unknown is True


@pytest.mark.parametrize(
    "payload",
    [
        {"connection_id": str(CONN), "to_number": "+971501234567"},
        {
            "connection_id": str(CONN),
            "to_number": "+971501234567",
            "text": "a",
            "template_parameters": ["x"],
        },
        {
            "connection_id": str(CONN),
            "to_number": "+971501234567",
            "template_name": "t",
            "language_code": "en",
            "document_id": str(uuid.uuid4()),
        },
        {
            "connection_id": str(CONN),
            "to_number": "+971501234567",
            "text": "x" * 1025,
            "document_id": str(uuid.uuid4()),
        },
        {
            "connection_id": str(CONN),
            "to_number": "+971501234567",
            "template_name": "t",
            "language_code": "en",
            "template_parameters": [""],
        },
        {
            "connection_id": str(CONN),
            "to_number": "+971501234567",
            "text": "a",
            "template_name": "t",
            "language_code": "en",
        },
        {"connection_id": str(CONN), "to_number": "+971501234567", "template_name": "t"},
        {"connection_id": str(CONN), "to_number": "0501234567", "text": "a"},
    ],
)
def test_whatsapp_payload_validation(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        OutboundWhatsApp.model_validate(payload)


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        (EMAIL_SEND, {"connection_id": str(CONN), "to": [], "subject": "x", "body_text": "y"}),
        (EMAIL_SEND, {**email(), "send_to": "attacker@example.com"}),
        (EMAIL_SEND, email(to=["not-an-address"])),
        ("fax.send", {}),
    ],
)
async def test_invalid_payloads_fail_permanently(
    kind: str, payload: dict[str, Any], tenant_a: TenantContext
) -> None:
    s, fake = sender()
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, kind, payload, idempotency_key="k")
    assert exc.value.retryable is False
    assert fake.executed == []


async def test_inactive_or_unknown_connection_fails_permanently(tenant_a: TenantContext) -> None:
    s, _ = sender(active=False)
    with pytest.raises(SendError, match="not active") as exc:
        await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    assert not exc.value.retryable
    none = ComposioMessagingSender(FakeComposioClient(), Resolver(None))
    with pytest.raises(SendError):
        await none.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")


async def test_wrong_channel_for_the_connection(tenant_a: TenantContext) -> None:
    s, _ = sender(IntegrationProvider.WHATSAPP, ref="pn")
    with pytest.raises(SendError, match="not an email account"):
        await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    s2, _ = sender(IntegrationProvider.GMAIL)
    msg = {"connection_id": str(CONN), "to_number": "+971501234567", "text": "a"}
    with pytest.raises(SendError, match="not a WhatsApp number"):
        await s2.send(tenant_a, WHATSAPP_SEND, msg, idempotency_key="k")


async def test_provider_errors_map_to_retry_or_fail(tenant_a: TenantContext) -> None:
    s, fake = sender()
    fake.push(Tools.GMAIL_SEND_EMAIL, ComposioUnavailableError("timeout"))
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    assert exc.value.retryable is True
    fake.push(Tools.GMAIL_SEND_EMAIL, ComposioRejectedError("400"))
    with pytest.raises(SendError) as exc:
        await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")
    assert exc.value.retryable is False
    fake.push(Tools.GMAIL_SEND_EMAIL, ToolResult(successful=False, data={}, error="quota"))
    with pytest.raises(SendError, match="failed at the provider"):
        await s.send(tenant_a, EMAIL_SEND, email(), idempotency_key="k")


async def test_disconnect_revokes_and_tolerates_already_gone(tenant_a: TenantContext) -> None:
    s, fake = sender()
    payload = {"connection_id": str(CONN), "account_id": "ca_gone"}
    result = await s.send(tenant_a, INTEGRATION_DISCONNECT, payload, idempotency_key="k")
    assert result.provider_message_id is None
    assert fake.deleted == ["ca_gone"]


def test_message_id_extraction() -> None:
    assert (
        _message_id(ToolResult(successful=True, data={"response_data": {"messageId": "x"}})) == "x"
    )
    assert _message_id(ToolResult(successful=True, data={"nothing": 1})) is None
