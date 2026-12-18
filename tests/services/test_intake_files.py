"""Inbound files through the Composio port (ADR 0108): tools return a file object `{name,
mimetype, s3url}` that the port downloads with a cap; WhatsApp media goes media id -> media URL ->
file; Outlook lists attachments separately. Hermetic: fake Composio, no database."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from app.clients.composio.base import (
    ComposioRejectedError,
    ComposioUnavailableError,
    ToolResult,
    Tools,
    find_remote_file,
)
from app.clients.composio.fake import FakeComposioClient
from app.clients.storage.fake import FakeStorage
from app.core.integration_constants import IntegrationProvider
from app.services.intake.normalize import AttachmentRef, normalize
from app.services.intake_service import (
    MAX_ATTACHMENT_BYTES,
    IntakeService,
    _outlook_attachment_refs,
)

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

PDF = b"%PDF-1.7 synthetic bill of lading"
URL = "https://s3.composio.example/files/bl.pdf?sig=1"


def service(fake: FakeComposioClient) -> IntakeService:
    return IntakeService(None, storage=FakeStorage(), composio=fake)  # type: ignore[arg-type]


def gmail_msg() -> Any:
    return normalize(
        IntegrationProvider.GMAIL,
        {"message_id": "18c1f0a", "threadId": "t1", "messageText": "see attached"},
    )


def file_result(**extra: Any) -> ToolResult:
    return ToolResult(
        successful=True,
        data={"file": {"name": "bl.pdf", "mimetype": "application/pdf", "s3url": URL}, **extra},
    )


REF = AttachmentRef(
    filename="BL draft.pdf", mime_type="application/pdf", size=33, provider_ref="a1"
)


async def test_gmail_attachment_is_downloaded_from_the_file_object() -> None:
    fake = FakeComposioClient()
    fake.push(Tools.GMAIL_GET_ATTACHMENT, file_result())
    fake.serve(URL, PDF)
    content = await service(fake)._fetch_attachment(gmail_msg(), REF, "ca_1")
    assert content == PDF
    [call] = fake.executed
    assert call.arguments == {
        "message_id": "18c1f0a",
        "attachment_id": "a1",
        "file_name": "BL draft.pdf",
    }
    assert fake.downloads == [URL]


async def test_an_inline_base64_result_still_works() -> None:
    fake = FakeComposioClient()
    fake.push(
        Tools.GMAIL_GET_ATTACHMENT,
        ToolResult(successful=True, data={"data": base64.b64encode(PDF).decode()}),
    )
    assert await service(fake)._fetch_attachment(gmail_msg(), REF, "ca_1") == PDF
    assert fake.downloads == []


@pytest.mark.parametrize(
    ("result", "served"),
    [
        (ToolResult(successful=False, data={}, error="nope"), None),  # tool failed
        (file_result(), b"x" * (MAX_ATTACHMENT_BYTES + 1)),  # over the cap
        (file_result(), ComposioRejectedError("download address refused")),  # blocked
        (file_result(), None),  # 404 at the storage
        (ComposioRejectedError("400"), None),
    ],
)
async def test_a_refused_fetch_leaves_the_attachment_undownloaded(
    result: ToolResult | Exception, served: bytes | Exception | None
) -> None:
    fake = FakeComposioClient()
    fake.push(Tools.GMAIL_GET_ATTACHMENT, result)
    if served is not None:
        fake.serve(URL, served)
    assert await service(fake)._fetch_attachment(gmail_msg(), REF, "ca_1") is None


async def test_an_unavailable_download_fails_the_task_so_it_is_retried() -> None:
    fake = FakeComposioClient()
    fake.push(Tools.GMAIL_GET_ATTACHMENT, file_result())
    fake.serve(URL, ComposioUnavailableError("timeout"))
    with pytest.raises(ComposioUnavailableError):
        await service(fake)._fetch_attachment(gmail_msg(), REF, "ca_1")


async def test_no_reference_or_no_account_fetches_nothing() -> None:
    fake = FakeComposioClient()
    no_ref = AttachmentRef(filename="a.pdf", mime_type=None, size=None, provider_ref=None)
    assert await service(fake)._fetch_attachment(gmail_msg(), no_ref, "ca_1") is None
    assert await service(fake)._fetch_attachment(gmail_msg(), REF, None) is None
    assert fake.executed == []


# ---------------------------------------------------------------- WhatsApp


def whatsapp_msg() -> Any:
    return normalize(
        IntegrationProvider.WHATSAPP,
        {
            "messages": [
                {
                    "id": "wamid.in1",
                    "from": "971501234567",
                    "type": "document",
                    "document": {"id": "media-9", "mime_type": "application/pdf"},
                }
            ]
        },
    )


async def test_whatsapp_media_goes_id_then_url_then_file() -> None:
    msg = whatsapp_msg()
    [ref] = msg.attachments
    fake = FakeComposioClient()
    media_url = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=9"
    fake.push(
        Tools.WHATSAPP_GET_MEDIA_INFO,
        ToolResult(
            successful=True,
            data={"url": media_url, "mime_type": "application/pdf", "file_size": len(PDF)},
        ),
    )
    fake.push(Tools.WHATSAPP_DOWNLOAD_MEDIA, file_result())
    fake.serve(URL, PDF)
    assert await service(fake)._fetch_attachment(msg, ref, "ca_wa") == PDF
    info, download = fake.executed
    assert (info.slug, info.arguments) == (Tools.WHATSAPP_GET_MEDIA_INFO, {"media_id": "media-9"})
    assert (download.slug, download.arguments) == (
        Tools.WHATSAPP_DOWNLOAD_MEDIA,
        {"media_url": media_url},
    )


@pytest.mark.parametrize(
    "info",
    [
        ToolResult(successful=False, data={}, error="expired"),
        ToolResult(successful=True, data={"id": "media-9"}),  # no url
        ToolResult(successful=True, data={"url": "http://lookaside.fbsbx.com/x"}),  # not https
    ],
)
async def test_whatsapp_media_without_a_usable_url_is_not_downloaded(info: ToolResult) -> None:
    msg = whatsapp_msg()
    fake = FakeComposioClient()
    fake.push(Tools.WHATSAPP_GET_MEDIA_INFO, info)
    assert await service(fake)._fetch_attachment(msg, msg.attachments[0], "ca_wa") is None
    assert [c.slug for c in fake.executed] == [Tools.WHATSAPP_GET_MEDIA_INFO]


# ---------------------------------------------------------------- Outlook


def outlook_event() -> Any:
    return normalize(IntegrationProvider.OUTLOOK, {"id": "AAMk-1", "event_type": "created"})


def outlook_message(**extra: Any) -> ToolResult:
    return ToolResult(
        successful=True,
        data={
            "response_data": {
                "id": "AAMk-1",
                "conversationId": "conv-1",
                "subject": "BL draft",
                "from": {"emailAddress": {"address": "docs@line-synthetic.example"}},
                "body": {"contentType": "text", "content": "Draft attached."},
                **extra,
            }
        },
    )


LISTED = ToolResult(
    successful=True,
    data={
        "response_data": {
            "value": [
                {"id": "att-1", "name": "BL.pdf", "contentType": "application/pdf", "size": 33},
                {"id": "att-2", "name": "", "contentType": "image/png"},  # unnamed: skipped
                {"name": "no-id.pdf"},  # no id: skipped
                "junk",
            ]
        }
    },
)


async def test_outlook_lists_attachments_the_message_leaves_out() -> None:
    fake = FakeComposioClient()
    fake.push(Tools.OUTLOOK_GET_MESSAGE, outlook_message(hasAttachments=True))
    fake.push(Tools.OUTLOOK_LIST_ATTACHMENTS, LISTED)
    full = await service(fake)._fetch_full(outlook_event(), "ca_ol")
    assert full.needs_fetch is False
    assert [(a.filename, a.provider_ref, a.mime_type, a.size) for a in full.attachments] == [
        ("BL.pdf", "att-1", "application/pdf", 33)
    ]
    assert fake.executed[1].arguments == {"message_id": "AAMk-1", "response_detail": "minimal"}

    fake.push(Tools.OUTLOOK_DOWNLOAD_ATTACHMENT, file_result())
    fake.serve(URL, PDF)
    assert await service(fake)._fetch_attachment(full, full.attachments[0], "ca_ol") == PDF
    download = fake.executed[-1]
    assert download.slug == Tools.OUTLOOK_DOWNLOAD_ATTACHMENT
    assert download.arguments == {
        "message_id": "AAMk-1",
        "attachment_id": "att-1",
        "file_name": "BL.pdf",
    }


@pytest.mark.parametrize(
    ("extra", "listed"),
    [
        ({}, None),  # no attachments: nothing listed
        ({"hasAttachments": True}, ToolResult(successful=False, data={}, error="x")),
    ],
)
async def test_outlook_without_listable_attachments_keeps_the_message(
    extra: dict[str, Any], listed: ToolResult | None
) -> None:
    fake = FakeComposioClient()
    fake.push(Tools.OUTLOOK_GET_MESSAGE, outlook_message(**extra))
    if listed is not None:
        fake.push(Tools.OUTLOOK_LIST_ATTACHMENTS, listed)
    full = await service(fake)._fetch_full(outlook_event(), "ca_ol")
    assert full.attachments == ()
    assert full.text == "Draft attached."
    assert len(fake.executed) == (1 if listed is None else 2)


def test_outlook_attachment_refs_are_capped() -> None:
    many = ToolResult(
        successful=True,
        data={"value": [{"id": f"a{i}", "name": f"f{i}.pdf"} for i in range(40)]},
    )
    assert len(_outlook_attachment_refs(many)) == 20


# ---------------------------------------------------------------- the file-object parser


@pytest.mark.parametrize(
    ("data", "url"),
    [
        ({"s3url": URL, "name": "a", "mimetype": "application/pdf"}, URL),
        ({"data": {"file": {"s3url": URL}}}, URL),
        ({"response_data": {"attachment": {"s3url": URL}}}, URL),
        ({"s3url": "http://insecure.example/x"}, None),
        ({"s3url": 42}, None),
        ({"a": {"b": {"c": {"d": {"s3url": URL}}}}}, None),  # deeper than we look
        ({}, None),
    ],
)
def test_find_remote_file(data: dict[str, Any], url: str | None) -> None:
    found = find_remote_file(data)
    assert (found.s3url if found else None) == url
