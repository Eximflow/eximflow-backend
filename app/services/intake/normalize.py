"""Provider payloads (Composio trigger events) to one `NormalizedMessage`. Pure, no I/O.

Payload shapes, checked against Composio's toolkit docs on 2026-12-01:

- Gmail `GMAIL_NEW_GMAIL_MESSAGE`: `message_id`, `thread_id`, `sender`, `to`, `subject`,
  `message_text`, `message_timestamp`, `attachment_list`, `label_ids`, `preview`, `payload` (the
  Gmail API message part tree with `headers`). TODO(verify): the field names inside
  `attachment_list` items (we accept Gmail's `filename`/`mimeType`/`attachmentId` and snake case).
- Outlook `OUTLOOK_MESSAGE_TRIGGER`: `id` and, when available, `outlook_message` (a Microsoft Graph
  message without the full body). The full message comes from `OUTLOOK_GET_MESSAGE` (Graph shape:
  `subject`, `from.emailAddress`, `toRecipients`, `ccRecipients`, `body.contentType/content`,
  `conversationId`, `receivedDateTime`, `internetMessageId`).
- WhatsApp: Composio's WhatsApp toolkit documents only a status trigger, no inbound-message
  trigger. TODO(verify): the inbound message event. We accept the WhatsApp Cloud API message object
  (`from`, `id`, `timestamp`, `type`, `text.body`, `context.forwarded`, `document`/`image`/...),
  which is what Meta delivers and what a Composio trigger would wrap.
"""

from __future__ import annotations

import base64
import binascii
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.services.intake.html_text import html_to_text

type JSON = Mapping[str, object]

# Headers kept on the message (no bodies, no tracking pixels): threading and authenticity.
KEPT_HEADERS = frozenset(
    {
        "message-id", "in-reply-to", "references", "reply-to", "return-path", "date",
        "authentication-results", "received-spf", "dkim-signature", "list-unsubscribe",
        "x-mailer", "x-originating-ip",
    }
)  # fmt: skip
MAX_HEADER_VALUE = 1000


class NormalizeError(ValueError):
    """The payload doesn't carry a message we can store (missing id, unknown shape)."""


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    filename: str
    mime_type: str | None
    size: int | None
    # How to fetch the bytes from the provider (Gmail attachmentId, WhatsApp media id).
    provider_ref: str | None
    # Bytes delivered inline in the event (rare; WhatsApp media always needs a download).
    content: bytes | None = None


@dataclass(frozen=True, slots=True)
class NormalizedMessage:
    provider: IntegrationProvider
    channel: ThreadChannel
    provider_message_id: str
    external_thread_id: str | None
    subject: str | None
    from_address: str | None
    from_name: str | None
    to: tuple[str, ...]
    cc: tuple[str, ...]
    sent_at: datetime | None
    text: str
    html: str | None
    headers: Mapping[str, str] = field(default_factory=dict)
    attachments: tuple[AttachmentRef, ...] = ()
    is_forwarded: bool = False
    forwarded_by: str | None = None
    # For forwarded email: the original sender found in the forwarded block (screened too).
    original_from: str | None = None
    language: str | None = None
    # The body is incomplete (Outlook events carry no body); the ingest step fetches the message.
    needs_fetch: bool = False
    # --- #659 member WhatsApp: the member who sent or forwarded it to the EximFlow number.
    sent_by_user_id: uuid.UUID | None = None


# ---------------------------------------------------------------- helpers


def _s(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _map(value: object) -> JSON:
    return value if isinstance(value, Mapping) else {}


def _list(value: object) -> list[object]:
    return list(value) if isinstance(value, list | tuple) else []


def parse_timestamp(value: object) -> datetime | None:
    """ISO 8601, RFC 2822, or Unix seconds/milliseconds (as number or digit string)."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float) or (isinstance(value, str) and value.strip().isdigit()):
        number = float(value)
        if number > 1e11:  # milliseconds
            number /= 1000
        return datetime.fromtimestamp(number, UTC)
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def addresses(value: object) -> tuple[str, ...]:
    """Lower-cased addresses from 'A <a@x>, b@y' strings or lists of them."""
    raw = [str(v) for v in value] if isinstance(value, list | tuple) else [str(value or "")]
    found = [addr.strip().lower() for _, addr in getaddresses(raw) if "@" in addr]
    return tuple(dict.fromkeys(found))


_FORWARD_SUBJECT = re.compile(r"^\s*(?:fwd?|fw|tr|wg|rv|enc|转发)\s*[:\uff1a]", re.IGNORECASE)
_FORWARDED_FROM = re.compile(
    r"^\s*(?:from|de|von|da|van|od|от|发件人|من)\s*[:\uff1a]\s*(.+)$", re.IGNORECASE | re.MULTILINE
)


def forwarded_original_sender(text: str) -> str | None:
    """The first "From: Name <addr>" line inside a forwarded block, as an address."""
    for match in _FORWARDED_FROM.finditer(text):
        _, addr = parseaddr(match.group(1))
        if "@" in addr:
            return addr.lower()
    return None


_SCRIPTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ar", re.compile(r"[؀-ۿ]")),
    ("hi", re.compile(r"[ऀ-ॿ]")),
    ("ja", re.compile(r"[぀-ヿ]")),
    ("ko", re.compile(r"[가-힯]")),
    ("zh", re.compile(r"[一-鿿]")),
    ("ru", re.compile(r"[Ѐ-ӿ]")),
    ("th", re.compile(r"[฀-๿]")),
)
_STOPWORDS: dict[str, frozenset[str]] = {
    "en": frozenset(
        [
            "the",
            "and",
            "please",
            "for",
            "with",
            "you",
            "our",
            "your",
            "this",
            "that",
            "from",
            "have",
            "will",
        ]
    ),
    "es": frozenset(
        ["el", "la", "los", "las", "por", "para", "con", "que", "una", "del", "gracias", "favor"]
    ),
    "pt": frozenset(["os", "as", "para", "com", "que", "uma", "não", "obrigado", "favor", "segue"]),
    "fr": frozenset(
        ["le", "la", "les", "des", "pour", "avec", "vous", "nous", "une", "merci", "est"]
    ),
    "de": frozenset(
        ["der", "die", "das", "und", "mit", "für", "sie", "wir", "ist", "bitte", "danke"]
    ),
    "hi-Latn": frozenset(
        ["hai", "hain", "kya", "aap", "hum", "ko", "ka", "ki", "mein", "nahi", "bhai", "kripya"]
    ),
}


def detect_language(text: str) -> str | None:
    """Rough language guess for display and routing (script first, then common words)."""
    sample = text[:4000]
    for code, pattern in _SCRIPTS:
        if len(pattern.findall(sample)) >= 3:
            return code
    words = re.findall(r"[a-zà-ÿ]+", sample.lower())
    if not words:
        return None
    scores = {code: sum(1 for w in words if w in stop) for code, stop in _STOPWORDS.items()}
    code, best = max(scores.items(), key=lambda kv: kv[1])
    return code if best >= 2 else None


def _headers_subset(raw: object) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in _list(raw):
        h = _map(item)
        name, value = _s(h.get("name")), _s(h.get("value"))
        if name and value and name.lower() in KEPT_HEADERS:
            out[name.lower()] = value[:MAX_HEADER_VALUE]
    return out


def _b64url(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def _gmail_html(part: JSON) -> str | None:
    """First text/html body in a Gmail API part tree."""
    if _s(part.get("mimeType")) == "text/html":
        data = _s(_map(part.get("body")).get("data"))
        if data:
            return _b64url(data)
    for child in _list(part.get("parts")):
        found = _gmail_html(_map(child))
        if found:
            return found
    return None


def _finish(msg: NormalizedMessage) -> NormalizedMessage:
    text = msg.text
    forwarded = msg.is_forwarded or bool(msg.subject and _FORWARD_SUBJECT.match(msg.subject))
    original = forwarded_original_sender(text) if forwarded else None
    return NormalizedMessage(
        **{
            **{f: getattr(msg, f) for f in msg.__dataclass_fields__},
            "is_forwarded": forwarded,
            "forwarded_by": msg.forwarded_by or (msg.from_address if forwarded else None),
            "original_from": original if original != msg.from_address else None,
            "language": msg.language or detect_language(f"{msg.subject or ''}\n{text}"),
        }
    )


# ---------------------------------------------------------------- providers


def normalize_gmail(data: JSON) -> NormalizedMessage:
    message_id = _s(data.get("message_id")) or _s(data.get("id"))
    if message_id is None:
        raise NormalizeError("gmail event has no message id")
    payload = _map(data.get("payload"))
    headers = _headers_subset(payload.get("headers"))
    all_headers = {
        (_s(_map(h).get("name")) or "").lower(): _s(_map(h).get("value")) or ""
        for h in _list(payload.get("headers"))
    }
    sender_name, sender_addr = parseaddr(_s(data.get("sender")) or all_headers.get("from", ""))
    html = _gmail_html(payload)
    text = _s(data.get("message_text")) or (html_to_text(html) if html else "") or ""
    attachments = []
    for item in _list(data.get("attachment_list")):
        a = _map(item)
        filename = _s(a.get("filename")) or _s(a.get("name"))
        if not filename:
            continue
        size = a.get("size")
        attachments.append(
            AttachmentRef(
                filename=filename,
                mime_type=_s(a.get("mimeType")) or _s(a.get("mime_type")),
                size=int(size)
                if isinstance(size, int | float | str) and str(size).isdigit()
                else None,
                provider_ref=_s(a.get("attachmentId")) or _s(a.get("attachment_id")),
            )
        )
    return _finish(
        NormalizedMessage(
            provider=IntegrationProvider.GMAIL,
            channel=ThreadChannel.EMAIL,
            provider_message_id=message_id,
            external_thread_id=_s(data.get("thread_id")),
            subject=_s(data.get("subject")) or _s(all_headers.get("subject")),
            from_address=sender_addr.lower() or None,
            from_name=sender_name or None,
            to=addresses(data.get("to") or all_headers.get("to")),
            cc=addresses(all_headers.get("cc")),
            sent_at=parse_timestamp(data.get("message_timestamp") or all_headers.get("date")),
            text=text,
            html=html,
            headers=headers,
            attachments=tuple(attachments),
        )
    )


def _graph_address(value: object) -> tuple[str | None, str | None]:
    email = _map(_map(value).get("emailAddress"))
    addr = _s(email.get("address"))
    return (_s(email.get("name")), addr.lower() if addr else None)


def normalize_outlook(data: JSON) -> NormalizedMessage:
    """An `OUTLOOK_MESSAGE_TRIGGER` event, or a full Graph message from `OUTLOOK_GET_MESSAGE`."""
    message = _map(data.get("outlook_message")) or _map(data.get("message")) or data
    message_id = _s(message.get("id")) or _s(data.get("id"))
    if message_id is None:
        raise NormalizeError("outlook event has no message id")
    name, addr = _graph_address(message.get("from") or message.get("sender"))
    body = _map(message.get("body"))
    content = _s(body.get("content"))
    is_html = (_s(body.get("contentType")) or "").lower() == "html"
    html = content if (content and is_html) else None
    text = (html_to_text(html) if html else content) or _s(message.get("bodyPreview")) or ""
    attachments = []
    for item in _list(message.get("attachments")):
        a = _map(item)
        filename = _s(a.get("name"))
        if filename:
            size = a.get("size")
            raw = _s(a.get("contentBytes"))
            attachments.append(
                AttachmentRef(
                    filename=filename,
                    mime_type=_s(a.get("contentType")),
                    size=size if isinstance(size, int) else None,
                    provider_ref=_s(a.get("id")),
                    content=base64.b64decode(raw) if raw else None,
                )
            )
    headers = _headers_subset(message.get("internetMessageHeaders"))
    if (imid := _s(message.get("internetMessageId"))) is not None:
        headers.setdefault("message-id", imid[:MAX_HEADER_VALUE])
    return _finish(
        NormalizedMessage(
            provider=IntegrationProvider.OUTLOOK,
            channel=ThreadChannel.EMAIL,
            provider_message_id=message_id,
            external_thread_id=_s(message.get("conversationId")),
            subject=_s(message.get("subject")),
            from_address=addr,
            from_name=name,
            to=tuple(a for _, a in map(_graph_address, _list(message.get("toRecipients"))) if a),
            cc=tuple(a for _, a in map(_graph_address, _list(message.get("ccRecipients"))) if a),
            sent_at=parse_timestamp(message.get("receivedDateTime") or message.get("sentDateTime")),
            text=text,
            html=html,
            headers=headers,
            attachments=tuple(attachments),
            needs_fetch=content is None,
        )
    )


_WHATSAPP_MEDIA = ("document", "image", "audio", "video", "sticker")


def normalize_whatsapp(data: JSON) -> NormalizedMessage:
    """One WhatsApp Cloud API message (optionally wrapped with `contacts`/`metadata`)."""
    message = _map(_list(data.get("messages"))[0]) if _list(data.get("messages")) else data
    message_id = _s(message.get("id"))
    sender = _s(message.get("from"))
    if message_id is None or sender is None:
        raise NormalizeError("whatsapp event has no message id or sender")
    phone = sender if sender.startswith("+") else f"+{sender}"
    contacts = [_map(c) for c in _list(data.get("contacts"))]
    name = next((_s(_map(c.get("profile")).get("name")) for c in contacts), None)
    business = _s(_map(data.get("metadata")).get("display_phone_number"))
    kind = _s(message.get("type")) or "text"
    text = _s(_map(message.get("text")).get("body")) or ""
    attachments: list[AttachmentRef] = []
    for media_kind in _WHATSAPP_MEDIA:
        media = _map(message.get(media_kind))
        if media:
            text = text or _s(media.get("caption")) or ""
            mime = _s(media.get("mime_type"))
            ext = (mime or "application/octet-stream").split("/")[-1].split(";")[0]
            attachments.append(
                AttachmentRef(
                    filename=_s(media.get("filename")) or f"{media_kind}-{message_id[-8:]}.{ext}",
                    mime_type=mime,
                    size=None,
                    provider_ref=_s(media.get("id")),
                )
            )
    context = _map(message.get("context"))
    forwarded = bool(context.get("forwarded") or context.get("frequently_forwarded"))
    return _finish(
        NormalizedMessage(
            provider=IntegrationProvider.WHATSAPP,
            channel=ThreadChannel.WHATSAPP,
            provider_message_id=message_id,
            # One thread per sender number (WhatsApp has no subject threading). A message a member
            # forwarded to the business number (the forwarding path, BUILD_PROMPT §13) is about
            # someone else's conversation, so each one starts its own thread to be linked.
            external_thread_id=None if forwarded else phone,
            subject=None,
            from_address=phone,
            from_name=name,
            to=(f"+{business.lstrip('+')}",) if business else (),
            cc=(),
            sent_at=parse_timestamp(message.get("timestamp")),
            text=text if kind != "unsupported" else "",
            html=None,
            headers={},
            attachments=tuple(attachments),
            is_forwarded=forwarded,
            forwarded_by=phone if forwarded else None,
        )
    )


def normalize(provider: IntegrationProvider, data: JSON) -> NormalizedMessage:
    match provider:
        case IntegrationProvider.GMAIL:
            return normalize_gmail(data)
        case IntegrationProvider.OUTLOOK:
            return normalize_outlook(data)
        case IntegrationProvider.WHATSAPP:
            return normalize_whatsapp(data)


def participants(msg: NormalizedMessage) -> list[str]:
    """Everyone on the message, sender first, de-duplicated."""
    people: Sequence[str | None] = (msg.from_address, *msg.to, *msg.cc)
    return list(dict.fromkeys(p for p in people if p))
