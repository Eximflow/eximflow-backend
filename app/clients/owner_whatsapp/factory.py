"""Owner WhatsApp factory — `OWNER_WHATSAPP_PROVIDER=none | fake` (#124).

`none` (the default) turns the channel off: linking answers 409 `owner_whatsapp_unavailable` and
no alert is queued. `fake` is allowed only in development and test (`Settings.allows_fakes`);
anywhere else it is a `ConfigError`. The vendor adapter (Meta Cloud API) is a separate ticket once
the owner decides (ADR 0210 §14 item 2).
"""

from __future__ import annotations

from functools import lru_cache

from app.clients.owner_whatsapp.base import OwnerWhatsApp
from app.core import channel_hold
from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigError


def build_owner_whatsapp(settings: Settings) -> OwnerWhatsApp | None:
    if channel_hold.blocked("whatsapp"):
        return None
    match settings.owner_whatsapp_provider:
        case "none":
            return None
        case "fake" if settings.allows_fakes:
            from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp

            secret = settings.owner_whatsapp_webhook_secret
            if secret is None:
                return FakeOwnerWhatsApp()
            return FakeOwnerWhatsApp(secret=secret.get_secret_value().encode("utf-8"))
    raise ConfigError(f"Unsupported owner WhatsApp provider: {settings.owner_whatsapp_provider!r}")


@lru_cache
def get_owner_whatsapp() -> OwnerWhatsApp | None:
    return build_owner_whatsapp(get_settings())
