"""Owner WhatsApp port (ADR 0004, ADR 0210 §7): EximFlow's own business number talking to a
workspace member's personal number. Vendor-free.

This is not the member-forwarding channel (`member_whatsapp`, #659) and not a workspace's own
WhatsApp Business connection (Composio). Only two callers use it:

- the outbox sender for `owner_whatsapp.send` items (`app.services.owner_channel_sender`), which
  calls `send_template` / `send_text_in_window`, always with the outbox item's idempotency key;
- the webhook `POST /api/v1/webhooks/owner-whatsapp`, which calls `verify_webhook` then
  `parse_inbound`, and the media copy task, which calls `download_media`.

Buttons (for phone approvals, #125): `send_template(..., buttons=[TemplateButton(id, title)])`
attaches quick-reply buttons; when the member taps one, the provider posts an inbound event of
kind `button` whose `button_id` is the `id` we sent. The port never interprets the id: #125 puts
an opaque one-time token there and resolves it itself. Free text never approves anything.

Vendor adapter (Meta WhatsApp Cloud API) waits for the owner's decision (ADR 0210 §14 item 2).
TODO(verify): Meta signs the raw body with the app secret (`X-Hub-Signature-256: sha256=<hex>`)
and needs a GET `hub.challenge` handshake when the webhook is registered; template sends need an
approved template name + language; quick-reply button payloads are limited in length; media is
fetched in two steps (media id -> short-lived URL -> bytes, the URL needs the access token).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.owner_whatsapp_constants import InboundKind

E164 = Annotated[str, StringConstraints(pattern=r"^\+[1-9][0-9]{6,14}$")]


class TemplateButton(BaseModel):
    """A quick-reply button: `id` comes back in the inbound `button` event, `title` is shown."""

    model_config = ConfigDict(frozen=True)

    id: Annotated[str, Field(min_length=1, max_length=256)]
    title: Annotated[str, Field(min_length=1, max_length=20)]


class SendReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_message_id: str


class InboundMedia(BaseModel):
    model_config = ConfigDict(frozen=True)

    media_id: Annotated[str, Field(min_length=1, max_length=255)]
    mime_type: Annotated[str, Field(min_length=1, max_length=127)]
    filename: str | None = None


class InboundEvent(BaseModel):
    """One message from a member's phone, normalised. Untrusted content (hard rule 3)."""

    model_config = ConfigDict(frozen=True)

    provider_message_id: Annotated[str, Field(min_length=1, max_length=255)]
    from_number: E164
    kind: InboundKind
    received_at: datetime
    text: Annotated[str, Field(max_length=4096)] | None = None
    media: InboundMedia | None = None
    # The `TemplateButton.id` of a tapped button (kind `button`).
    button_id: Annotated[str, Field(max_length=256)] | None = None
    # --- #659 member WhatsApp: the member forwarded someone else's message (WhatsApp does not
    # pass on the author), and the caption sent with a media file.
    # TODO(verify): Meta Cloud API marks forwards as `context.forwarded` /
    # `context.frequently_forwarded` and puts captions in `<type>.caption`.
    forwarded: bool = False
    caption: Annotated[str, Field(max_length=4096)] | None = None


class MediaContent(BaseModel):
    model_config = ConfigDict(frozen=True)

    data: bytes
    mime_type: str


class OwnerWhatsAppError(Exception):
    """A call that did not succeed. `retryable`: trying again later may work (5xx, timeouts, rate
    limits); otherwise the provider refused it for good (bad number, unknown template)."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class InboundParseError(Exception):
    """The webhook body is not what the provider sends."""


class OwnerWhatsApp(Protocol):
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
        """Send an approved template (allowed at any time). A repeat with the same
        `idempotency_key` returns the first receipt instead of sending again."""
        ...

    async def send_text_in_window(self, to: str, text: str, *, idempotency_key: str) -> SendReceipt:
        """Free text; only allowed within 24 hours of the member's last message (the caller
        checks the window)."""
        ...

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        """True only when `body` carries a valid provider signature."""
        ...

    def parse_inbound(self, body: bytes) -> list[InboundEvent]:
        """The member messages in a verified webhook body (status updates are dropped). Raises
        `InboundParseError` for a body the provider would never send."""
        ...

    async def download_media(self, media_id: str) -> MediaContent:
        """The bytes of an inbound media file (raises `OwnerWhatsAppError`)."""
        ...
