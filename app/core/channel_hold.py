"""Release-wide hold, independent of installed credentials and tenant settings."""

from app.core.exceptions import BadRequestError

WHATSAPP_ENABLED = False


def blocked(channel: object) -> bool:
    return not WHATSAPP_ENABLED and channel == "whatsapp"


def require_available(channel: object) -> None:
    if blocked(channel):
        raise BadRequestError("WhatsApp is currently unavailable.")
