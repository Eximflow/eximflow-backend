"""Scripted `WebFetcher` for tests and local runs (#169).

Pages are set per URL; every fetch is recorded. The same URL guard (without DNS), content-type
allow-list and size limit apply, so callers see the real refusals."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.clients.web_fetch.base import (
    MAX_BYTES,
    FetchedPage,
    FetchRefusal,
    WebFetchError,
    allowed_kind,
)
from app.core import clock
from app.core.url_guard import UnsafeUrlError, check_outbound_url


@dataclass
class FakePage:
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    status: int = 200


@dataclass
class FakeWebFetcher:
    pages: dict[str, FakePage | WebFetchError] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    max_bytes: int = MAX_BYTES

    def set(self, url: str, page: FakePage | WebFetchError) -> None:
        self.pages[url] = page

    async def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        try:
            checked = check_outbound_url(url)
        except UnsafeUrlError as exc:
            raise WebFetchError(FetchRefusal.URL_BLOCKED, exc.code) from exc
        page = self.pages.get(checked)
        if page is None:
            raise WebFetchError(FetchRefusal.HTTP_ERROR, "no fake page", status=404)
        if isinstance(page, WebFetchError):
            raise page
        if not 200 <= page.status < 300:
            raise WebFetchError(FetchRefusal.HTTP_ERROR, str(page.status), status=page.status)
        media, kind, charset = allowed_kind(page.content_type)
        if len(page.body) > self.max_bytes:
            raise WebFetchError(FetchRefusal.TOO_LARGE, str(len(page.body)))
        return FetchedPage(
            url=checked,
            final_url=checked,
            content_type=media,
            kind=kind,
            charset=charset,
            body=page.body,
            fetched_at=clock.now(),
        )
