"""In-memory owner WhatsApp (development and test only; ADR 0004).

Records every send (idempotent by key), signs and verifies webhook bodies with an HMAC-SHA256 of
the raw body in `X-Fake-Signature: sha256=<hex>` (the shape Meta uses), and serves media added
with `add_media`. The webhook body it parses is its own normalised JSON:

    {"messages": [{"id": "wamid.1", "from": "+919820012345", "type": "text", "text": "hi",
                   "timestamp": "2026-12-12T10:00:00+00:00"}]}

`type` is `text`, `media` (with `"media": {"id", "mime_type", "filename"?}`), `button` (with
`"button_id"`) or anything else (`other`). Optional (#659): `"forwarded": true` for a forwarded
message and `"caption"` for the text sent with a media file.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import ValidationError

from app.clients.owner_whatsapp.base import (
    InboundEvent,
    InboundMedia,
    InboundParseError,
    MediaContent,
    OwnerWhatsAppError,
    SendReceipt,
    TemplateButton,
)
from app.core.owner_whatsapp_constants import InboundKind

SIGNATURE_HEADER = "x-fake-signature"


@dataclass(frozen=True)
class SentMessage:
    to: str
    idempotency_key: str
    template: str | None = None
    params: tuple[str, ...] = ()
    buttons: tuple[TemplateButton, ...] = ()
    language: str | None = None
    text: str | None = None


@dataclass
class FakeOwnerWhatsApp:
    secret: bytes = b"fake-owner-whatsapp-secret"
    sent: list[SentMessage] = field(default_factory=list)
    media: dict[str, MediaContent] = field(default_factory=dict)
    # The next send raises this (once).
    fail_next: OwnerWhatsAppError | None = None
    _receipts: dict[str, SendReceipt] = field(default_factory=dict)

    # ------------------------------------------------------------------ sending

    def _send(self, message: SentMessage) -> SendReceipt:
        known = self._receipts.get(message.idempotency_key)
        if known is not None:
            return known
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        receipt = SendReceipt(provider_message_id=f"fake-wamid-{len(self._receipts) + 1}")
        self._receipts[message.idempotency_key] = receipt
        self.sent.append(message)
        return receipt

    async def send_template(
        self,
        to: str,
        template: str,
        params: Sequence[str],
        buttons: Sequence[TemplateButton] = (),
        *,
        language: str,
        idempotency_key: str,
    ) -> SendReceipt:
        return self._send(
            SentMessage(
                to=to,
                idempotency_key=idempotency_key,
                template=template,
                params=tuple(params),
                buttons=tuple(buttons),
                language=language,
            )
        )

    async def send_text_in_window(self, to: str, text: str, *, idempotency_key: str) -> SendReceipt:
        return self._send(SentMessage(to=to, idempotency_key=idempotency_key, text=text))

    # ------------------------------------------------------------------ inbound

    def sign(self, body: bytes) -> str:
        return "sha256=" + hmac.new(self.secret, body, hashlib.sha256).hexdigest()

    def signed_headers(self, body: bytes) -> dict[str, str]:
        return {SIGNATURE_HEADER: self.sign(body), "content-type": "application/json"}

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        lowered = {k.lower(): v for k, v in headers.items()}
        given = lowered.get(SIGNATURE_HEADER, "")
        if not self.secret or not given.startswith("sha256="):
            return False
        return hmac.compare_digest(given, self.sign(body))

    def parse_inbound(self, body: bytes) -> list[InboundEvent]:
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InboundParseError("not JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("messages", []), list):
            raise InboundParseError("no messages list")
        events: list[InboundEvent] = []
        for raw in data.get("messages", []):
            if not isinstance(raw, dict):
                raise InboundParseError("a message is not an object")
            kind_value = raw.get("type")
            kind = (
                InboundKind(kind_value)
                if kind_value in {k.value for k in InboundKind}
                else InboundKind.OTHER
            )
            media = raw.get("media")
            try:
                events.append(
                    InboundEvent(
                        provider_message_id=str(raw.get("id") or ""),
                        from_number=str(raw.get("from") or ""),
                        kind=kind,
                        received_at=datetime.fromisoformat(str(raw.get("timestamp"))),
                        text=raw.get("text") if isinstance(raw.get("text"), str) else None,
                        media=(
                            InboundMedia(
                                media_id=str(media.get("id") or ""),
                                mime_type=str(media.get("mime_type") or ""),
                                filename=media.get("filename"),
                            )
                            if isinstance(media, dict)
                            else None
                        ),
                        button_id=(
                            raw.get("button_id") if isinstance(raw.get("button_id"), str) else None
                        ),
                        # --- #659 member WhatsApp: forwards and media captions.
                        forwarded=raw.get("forwarded") is True,
                        caption=raw.get("caption") if isinstance(raw.get("caption"), str) else None,
                    )
                )
            except (ValidationError, ValueError) as exc:
                raise InboundParseError("a message is malformed") from exc
        return events

    def add_media(self, media_id: str, data: bytes, mime_type: str) -> None:
        self.media[media_id] = MediaContent(data=data, mime_type=mime_type)

    async def download_media(self, media_id: str) -> MediaContent:
        found = self.media.get(media_id)
        if found is None:
            raise OwnerWhatsAppError("media not found", retryable=False)
        return found
