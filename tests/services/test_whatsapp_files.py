"""WhatsApp files from the composer (ADR 0108): types WhatsApp takes, its size per type, the body as
caption; and the name a recipient sees for an attached document."""

from __future__ import annotations

import pytest

from app.core.exceptions import ValidationFailedError
from app.core.message_constants import MAX_ATTACHMENT_BYTES, WHATSAPP_CAPTION_MAX
from app.models.document import Document
from app.services.delivery_service import attachment_filename
from app.services.message_service import MessageService

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")


def document(mime: str = "application/pdf", size: int = 1000) -> Document:
    return Document(
        document_type_code="BL",
        original_filename="bl.pdf",
        mime_type=mime,
        size_bytes=size,
    )


@pytest.mark.parametrize(
    "mime",
    [
        "application/pdf",
        "APPLICATION/PDF; charset=binary",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "image/jpeg",
        "image/png",
    ],
)
def test_types_whatsapp_takes(mime: str) -> None:
    MessageService._check_whatsapp_file(document(mime), "BL copy attached")


@pytest.mark.parametrize(
    ("doc", "body", "code"),
    [
        (document("text/plain"), "hi", "whatsapp_file_type"),
        (document("application/zip"), "hi", "whatsapp_file_type"),
        (document("image/png", 5 * 10**6 + 1), "hi", "whatsapp_file_too_large"),
        (document("application/pdf", MAX_ATTACHMENT_BYTES + 1), "hi", "whatsapp_file_too_large"),
        (document(), "x" * (WHATSAPP_CAPTION_MAX + 1), "whatsapp_caption_too_long"),
    ],
)
def test_what_whatsapp_refuses(doc: Document, body: str, code: str) -> None:
    with pytest.raises(ValidationFailedError) as exc:
        MessageService._check_whatsapp_file(doc, body)
    assert exc.value.details is not None
    assert exc.value.details["code"] == code


def test_the_caption_may_be_exactly_the_limit() -> None:
    MessageService._check_whatsapp_file(document(), "x" * WHATSAPP_CAPTION_MAX)


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("INV-0418.pdf", "INV-0418.pdf"),
        ("../../etc/passwd", "etcpasswd"),
        ('C:\\docs\\bl "final".pdf', "Cdocsbl final.pdf"),
        ("line\nbreak\x00.pdf", "linebreak.pdf"),
        ("  ...  ", "document"),
        ("a" * 300 + ".pdf", "a" * 196 + ".pdf"),  # 200 characters, extension kept
        ("b" * 300, "b" * 200),
    ],
)
def test_attachment_filename(name: str, shown: str) -> None:
    assert attachment_filename(name) == shown
