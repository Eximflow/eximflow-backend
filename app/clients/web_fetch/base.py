"""`WebFetcher`: reads one public web page for regulatory watch (#169, ADR 0269).

Every fetch is limited the same way, whatever the implementation:

- the URL passes the outbound URL guard (`app.core.url_guard`, SSRF): https only, no userinfo, no
  internal host or address; the real client resolves once and connects to the addresses it
  checked (DNS rebinding), and every redirect hop is checked again;
- the site's robots.txt is respected (RFC 9309: a 4xx robots.txt allows everything; a 5xx or an
  unreachable one allows nothing);
- at most `MAX_BYTES` (5 MB) of body and `TIMEOUT_S` (20 s) for the whole fetch, robots.txt
  included;
- only HTML, PDF, XML and JSON are read.

A refused or failed fetch raises `WebFetchError` with a `FetchRefusal` code; nothing is retried
here (the next scheduled check tries again).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Protocol

MAX_BYTES: Final = 5 * 1024 * 1024
TIMEOUT_S: Final = 20.0
MAX_REDIRECTS: Final = 5
ROBOTS_MAX_BYTES: Final = 512 * 1024


class ContentKind(StrEnum):
    HTML = "html"
    PDF = "pdf"
    XML = "xml"
    JSON = "json"


# Media type (lower case, no parameters) -> what it is read as.
ALLOWED_CONTENT_TYPES: Final[dict[str, ContentKind]] = {
    "text/html": ContentKind.HTML,
    "application/xhtml+xml": ContentKind.HTML,
    "application/pdf": ContentKind.PDF,
    "application/xml": ContentKind.XML,
    "text/xml": ContentKind.XML,
    "application/rss+xml": ContentKind.XML,
    "application/atom+xml": ContentKind.XML,
    "application/json": ContentKind.JSON,
}


class FetchRefusal(StrEnum):
    URL_BLOCKED = "url_blocked"
    ROBOTS_DISALLOWED = "robots_disallowed"
    TOO_LARGE = "too_large"
    TIMEOUT = "timeout"
    CONTENT_TYPE_NOT_ALLOWED = "content_type_not_allowed"
    HTTP_ERROR = "http_error"
    TOO_MANY_REDIRECTS = "too_many_redirects"


class WebFetchError(Exception):
    """The page was not read. `code` says why; `detail` is for logs only."""

    def __init__(self, code: FetchRefusal, detail: str = "", *, status: int | None = None) -> None:
        super().__init__(f"{code.value}: {detail}" if detail else code.value)
        self.code = code
        self.detail = detail
        self.status = status


@dataclass(frozen=True, slots=True)
class FetchedPage:
    url: str
    final_url: str
    content_type: str  # media type, lower case, without parameters
    kind: ContentKind
    charset: str | None
    body: bytes
    fetched_at: datetime


def media_type(header: str | None) -> tuple[str, str | None]:
    """The media type and charset of a Content-Type header value."""
    if not header:
        return "", None
    parts = [p.strip() for p in header.split(";")]
    charset = None
    for p in parts[1:]:
        key, _, value = p.partition("=")
        if key.strip().lower() == "charset" and value.strip():
            charset = value.strip().strip('"').lower()
    return parts[0].lower(), charset


def allowed_kind(header: str | None) -> tuple[str, ContentKind, str | None]:
    """The media type, its kind and charset; refuses a type outside the allow-list."""
    media, charset = media_type(header)
    kind = ALLOWED_CONTENT_TYPES.get(media)
    if kind is None:
        raise WebFetchError(FetchRefusal.CONTENT_TYPE_NOT_ALLOWED, media or "none")
    return media, kind, charset


class WebFetcher(Protocol):
    async def fetch(self, url: str) -> FetchedPage:
        """Read `url` within the limits above, or raise `WebFetchError`."""
        ...
