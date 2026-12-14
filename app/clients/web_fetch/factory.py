"""`WebFetcher` factory: `WEB_FETCH_PROVIDER` http | fake (development/test). One per process."""

from __future__ import annotations

from functools import lru_cache

from app.clients.web_fetch.base import WebFetcher
from app.core.config import get_settings
from app.core.exceptions import ConfigError


@lru_cache
def get_web_fetcher() -> WebFetcher:
    settings = get_settings()
    match settings.web_fetch_provider:
        case "http":
            from app.clients.web_fetch.http import HttpWebFetcher

            return HttpWebFetcher(user_agent=settings.web_fetch_user_agent)
        case "fake" if settings.allows_fakes:
            from app.clients.web_fetch.fake import FakeWebFetcher

            return FakeWebFetcher()
    raise ConfigError(f"Unsupported web fetch provider: {settings.web_fetch_provider!r}")
