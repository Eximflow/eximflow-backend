"""`MessagingSender` over Composio: email (Gmail, Outlook), WhatsApp, and connection revocation.

Called only by the outbox dispatcher (see `app.clients.channels.base` for the wiring note).
Composio's send tools take no idempotency key, so the dispatcher's at-most-once claim of the
outbox row (status `dispatching`, ADR 0009) is what prevents a double send.

Channel shapes (ADR 0108, toolkit pages read 2026-12-01):

- Gmail: `GMAIL_SEND_EMAIL`, or `GMAIL_REPLY_TO_THREAD` inside the conversation's thread when the
  sending account is the one it arrived on. Recipients are always ours (`recipient_email` +
  `extra_recipients`, `cc`, `bcc`). Attachments: our documents, staged under the tool slug that
  sends them, at most 20 MiB together (the tool's limit before encoding).
- Outlook: `OUTLOOK_SEND_EMAIL` with every To recipient in `to` (comma-separated), `cc_emails`,
  `bcc_emails` and `save_to_sent_items`. Microsoft Graph answers 202 without an id; the sent-key
  record keeps a reference of our own. Not used: `OUTLOOK_REPLY_EMAIL` (it answers whoever the
  original message names, possibly a Reply-To set by the sender: recipients from message content,
  hard rule 3), and draft + send (two calls, a stranded draft when the second fails, and the
  draft's id changes when it moves to Sent Items). An Outlook reply is a new message to our
  recipients.
- WhatsApp: text (`WHATSAPP_SEND_MESSAGE`), an approved template with its body variables as Meta's
  `components` (`WHATSAPP_SEND_TEMPLATE_MESSAGE`), or one document: staged, uploaded to WhatsApp
  (`WHATSAPP_UPLOAD_MEDIA` -> media id) and sent by id (`WHATSAPP_SEND_MEDIA_BY_ID`) with the text
  as its caption. No public link to our storage is ever handed out (`WHATSAPP_SEND_MEDIA` would
  need one).

Everything before the provider call that sends (loading documents, staging, uploading media)
reaches nobody: its failures are never "delivery unconfirmed".
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import JsonValue, ValidationError

from app.clients.channels.base import (
    EMAIL_SEND,
    INTEGRATION_DISCONNECT,
    WHATSAPP_SEND,
    AttachmentFile,
    AttachmentLoader,
    ConnectionResolver,
    ConnectionTarget,
    DisconnectRequest,
    OutboundEmail,
    OutboundWhatsApp,
    SendError,
    SendResult,
)
from app.clients.composio.base import (
    ComposioClient,
    ComposioRejectedError,
    ComposioUnavailableError,
    ToolResult,
    Tools,
    file_mimetype,
)
from app.core import channel_hold
from app.core.integration_constants import IntegrationProvider
from app.core.message_constants import MAX_ATTACHMENT_BYTES, WHATSAPP_MEDIA
from app.core.tenancy import TenantContext

_EMAIL_PROVIDERS = (IntegrationProvider.GMAIL, IntegrationProvider.OUTLOOK)

# Attachments together, raw bytes. Gmail: "limited to 20 MiB in total before encoding".
GMAIL_ATTACHMENT_BYTES: Final = MAX_ATTACHMENT_BYTES
# Outlook: Microsoft Graph takes files up to 3 MB inline; larger ones need an upload session on a
# draft. TODO(verify): whether OUTLOOK_SEND_EMAIL handles > 3 MB itself; until a live send proves
# it, refusing beats a failed or attachment-less send.
OUTLOOK_ATTACHMENT_BYTES: Final = 3 * 2**20


def _first_str(result: ToolResult, keys: Sequence[str]) -> str | None:
    for container in (result.data, result.data.get("response_data")):
        if isinstance(container, dict):
            for key in keys:
                value = container.get(key)
                if isinstance(value, str) and value:
                    return value
    return None


def _message_id(result: ToolResult) -> str | None:
    """Gmail answers with the sent message's `id`; some tools nest it under `response_data`."""
    found = _first_str(result, ("id", "message_id", "messageId"))
    if found is not None:
        return found
    for container in (result.data, result.data.get("response_data")):
        if isinstance(container, dict):
            messages = container.get("messages")  # WhatsApp Cloud API: {"messages": [{"id"}]}
            if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                wa_id = messages[0].get("id")
                if isinstance(wa_id, str):
                    return wa_id
    return None


def template_components(parameters: Sequence[str]) -> list[JsonValue]:
    """Meta's send payload for a template's body variables, in order (positional `{{n}}`).
    TODO(verify): Composio's `components` item schema (`scripts/composio_smoke.py` prints it)."""
    return [
        {
            "type": "body",
            "parameters": [{"type": "text", "text": value} for value in parameters],
        }
    ]


class ComposioMessagingSender:
    def __init__(
        self,
        composio: ComposioClient,
        resolve: ConnectionResolver,
        attachments: AttachmentLoader | None = None,
    ) -> None:
        self._composio = composio
        self._resolve = resolve
        self._attachments = attachments

    @property
    def kinds(self) -> frozenset[str]:
        return frozenset({EMAIL_SEND, WHATSAPP_SEND, INTEGRATION_DISCONNECT})

    async def send(
        self,
        ctx: TenantContext,
        kind: str,
        payload: Mapping[str, JsonValue],
        *,
        idempotency_key: str,
    ) -> SendResult:
        if kind == "whatsapp.send" and channel_hold.blocked("whatsapp"):
            raise SendError("channel_disabled", retryable=False)
        try:
            match kind:
                case "email.send":
                    return await self._email(ctx, OutboundEmail.model_validate(payload))
                case "whatsapp.send":
                    return await self._whatsapp(ctx, OutboundWhatsApp.model_validate(payload))
                case "integration.disconnect":
                    return await self._disconnect(DisconnectRequest.model_validate(payload))
        except ValidationError as exc:
            raise SendError(f"invalid {kind} payload", retryable=False) from exc
        except ComposioUnavailableError as exc:
            raise SendError(
                f"{kind}: provider unavailable",
                retryable=True,
                delivered_unknown=not exc.not_sent,
            ) from exc
        except ComposioRejectedError as exc:
            raise SendError(f"{kind}: provider rejected the request", retryable=False) from exc
        raise SendError(f"unsupported outbox kind {kind}", retryable=False)

    async def _target(
        self, ctx: TenantContext, payload: OutboundEmail | OutboundWhatsApp
    ) -> ConnectionTarget:
        target = await self._resolve(ctx, payload.connection_id)
        if target is None or not target.active:
            raise SendError("the connection is not active", retryable=False)
        return target

    def _checked(self, result: ToolResult, what: str) -> ToolResult:
        if not result.successful:
            raise SendError(f"{what} failed at the provider", retryable=False)
        return result

    # ---------------------------------------------------------------- files (nothing sent yet)

    async def _files(
        self, ctx: TenantContext, document_ids: Sequence[uuid.UUID], *, limit: int
    ) -> list[AttachmentFile]:
        if not document_ids:
            return []
        if self._attachments is None:
            raise SendError("no attachment loader", retryable=False, code="attachment_unavailable")
        files: list[AttachmentFile] = []
        for document_id in document_ids:
            try:
                file = await self._attachments(ctx, document_id)
            except Exception as exc:  # storage trouble: nothing left, try again later
                raise SendError(
                    "attachment could not be read", retryable=True, code="attachment_unavailable"
                ) from exc
            if file is None:
                raise SendError(
                    "attachment is gone", retryable=False, code="attachment_unavailable"
                )
            files.append(file)
        if sum(len(f.content) for f in files) > limit:
            raise SendError(
                f"attachments over {limit} bytes", retryable=False, code="attachments_too_large"
            )
        return files

    async def _stage(self, tool_slug: str, files: Sequence[AttachmentFile]) -> list[JsonValue]:
        staged: list[JsonValue] = []
        for file in files:
            try:
                uploaded = await self._composio.stage_file(
                    tool_slug=tool_slug,
                    filename=file.filename,
                    mimetype=file_mimetype(file.mime_type),
                    content=file.content,
                )
            except ComposioUnavailableError as exc:
                raise SendError("attachment upload failed", retryable=True) from exc
            except ComposioRejectedError as exc:
                raise SendError("attachment refused by the provider", retryable=False) from exc
            staged.append(uploaded.as_argument())
        return staged

    # ---------------------------------------------------------------- email

    async def _email(self, ctx: TenantContext, email: OutboundEmail) -> SendResult:
        target = await self._target(ctx, email)
        if target.provider not in _EMAIL_PROVIDERS:
            raise SendError("connection is not an email account", retryable=False)
        html = email.body_html is not None
        body = email.body_html if email.body_html is not None else email.body_text
        args: dict[str, JsonValue]
        if target.provider is IntegrationProvider.GMAIL:
            files = await self._files(ctx, email.attachments, limit=GMAIL_ATTACHMENT_BYTES)
            if email.reply_to_thread_id:
                slug = Tools.GMAIL_REPLY_TO_THREAD
                args = {"thread_id": email.reply_to_thread_id, "message_body": body}
            else:
                slug = Tools.GMAIL_SEND_EMAIL
                args = {"subject": email.subject, "body": body}
            args |= {
                "recipient_email": email.to[0],
                "extra_recipients": list(email.to[1:]),
                "cc": list(email.cc),
                "bcc": list(email.bcc),
                "is_html": html,
            }
        else:
            files = await self._files(ctx, email.attachments, limit=OUTLOOK_ATTACHMENT_BYTES)
            slug = Tools.OUTLOOK_SEND_EMAIL
            args = {
                "to": ",".join(email.to),
                "subject": email.subject,
                "body": body,
                "is_html": html,
                "cc_emails": list(email.cc),
                "bcc_emails": list(email.bcc),
                # So a person can check Sent Items when a send is unconfirmed (ADR 0040).
                "save_to_sent_items": True,
            }
        if files:
            # TODO(verify): that a list is accepted ("a single file or a list of files").
            args["attachment"] = await self._stage(slug, files)
        result = self._checked(
            await self._composio.execute(slug, account_id=target.account_id, arguments=args),
            "send email",
        )
        return SendResult(provider=target.provider, provider_message_id=_message_id(result))

    # ---------------------------------------------------------------- WhatsApp

    async def _whatsapp(self, ctx: TenantContext, msg: OutboundWhatsApp) -> SendResult:
        target = await self._target(ctx, msg)
        if target.provider is not IntegrationProvider.WHATSAPP or not target.provider_account_ref:
            raise SendError("connection is not a WhatsApp number", retryable=False)
        args: dict[str, JsonValue] = {
            "phone_number_id": target.provider_account_ref,
            "to_number": msg.to_number.lstrip("+"),
        }
        if msg.template_name is not None:
            slug = Tools.WHATSAPP_SEND_TEMPLATE
            args |= {"template_name": msg.template_name, "language_code": msg.language_code}
            if msg.template_parameters:
                args["components"] = template_components(msg.template_parameters)
        elif msg.document_id is not None:
            slug = Tools.WHATSAPP_SEND_MEDIA_BY_ID
            args |= await self._whatsapp_media(ctx, target, msg.document_id)
            if msg.text:
                args["caption"] = msg.text
        else:
            slug = Tools.WHATSAPP_SEND_MESSAGE
            args["text"] = msg.text
        result = self._checked(
            await self._composio.execute(slug, account_id=target.account_id, arguments=args),
            "send WhatsApp message",
        )
        return SendResult(provider=target.provider, provider_message_id=_message_id(result))

    async def _whatsapp_media(
        self, ctx: TenantContext, target: ConnectionTarget, document_id: uuid.UUID
    ) -> dict[str, JsonValue]:
        """Upload one document to WhatsApp; returns the media arguments of the send."""
        [file] = await self._files(ctx, [document_id], limit=MAX_ATTACHMENT_BYTES)
        media = WHATSAPP_MEDIA.get(file_mimetype(file.mime_type))
        if media is None:
            raise SendError(
                "WhatsApp doesn't take this file type",
                retryable=False,
                code="attachment_type_unsupported",
            )
        media_type, max_bytes = media
        if len(file.content) > max_bytes:
            raise SendError(
                "file too large for WhatsApp", retryable=False, code="attachments_too_large"
            )
        [staged] = await self._stage(Tools.WHATSAPP_UPLOAD_MEDIA, [file])
        try:
            uploaded = await self._composio.execute(
                Tools.WHATSAPP_UPLOAD_MEDIA,
                account_id=target.account_id,
                arguments={
                    "phone_number_id": target.provider_account_ref,
                    "media_type": media_type,
                    "file_to_upload": staged,
                },
            )
        except ComposioUnavailableError as exc:  # an upload reaches nobody
            raise SendError("WhatsApp media upload failed", retryable=True) from exc
        media_id = _first_str(self._checked(uploaded, "WhatsApp media upload"), ("id", "media_id"))
        if media_id is None:
            raise SendError("WhatsApp media upload returned no id", retryable=False)
        args: dict[str, JsonValue] = {"media_id": media_id, "media_type": media_type}
        if media_type == "document":
            args["filename"] = file.filename
        return args

    # ---------------------------------------------------------------- revocation

    async def _disconnect(self, req: DisconnectRequest) -> SendResult:
        # Already gone at Composio (rejected): revocation achieved, nothing to retry.
        with contextlib.suppress(ComposioRejectedError):
            await self._composio.delete_account(req.account_id)
        return SendResult(provider=None, provider_message_id=None)
