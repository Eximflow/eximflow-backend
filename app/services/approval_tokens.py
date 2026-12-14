"""One-time approval tokens (#125, ADR 0210 §7): pure helpers, no I/O.

A token is 32 random bytes (URL-safe base64, 43 characters). Only its HMAC-SHA256 under the
server key (`APPROVAL_TOKEN_KEY`) is stored (`approval_action_tokens.token_hash`), so a database
read never yields a usable token. A row binds the token to one approval version, one membership
and one action (`approve`, `reject` or `step_up`), expires after `APPROVAL_TOKEN_TTL` and is used
once. Lookups go by the hash; the stored hash is then compared again in constant time.

A WhatsApp button carries `<action>:<token>` as its id, so the inbound payload is
`{token, action}`; the action in the id must match the one the row was issued for.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime

from app.core.config import Settings
from app.core.exceptions import ConfigError
from app.core.owner_channel_constants import APPROVAL_TOKEN_TTL, ApprovalTokenAction

# Development and test only (`Settings.allows_fakes`); everywhere else the key is required.
_DEV_TOKEN_KEY = b"eximflow-dev-approval-token-key"
TOKEN_BYTES = 32
# `secrets.token_urlsafe(32)`: 43 characters of the URL-safe base64 alphabet.
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")


def token_key(settings: Settings) -> bytes:
    if settings.approval_token_key is not None:
        value = settings.approval_token_key.get_secret_value()
        if value:
            return value.encode("utf-8")
    if settings.allows_fakes:
        return _DEV_TOKEN_KEY
    raise ConfigError("APPROVAL_TOKEN_KEY is required outside development and test")


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def well_formed(token: str) -> bool:
    return bool(_TOKEN.match(token))


def hash_token(key: bytes, token: str) -> str:
    """HMAC-SHA256 hex of the token under the server key (what is stored)."""
    return hmac.new(key, token.encode("ascii"), hashlib.sha256).hexdigest()


def matches(key: bytes, token: str, stored_hash: str) -> bool:
    """Constant-time check that `token` is the one `stored_hash` was made from."""
    if not well_formed(token) or not _HASH.match(stored_hash):
        return False
    return hmac.compare_digest(hash_token(key, token), stored_hash)


def expiry(now: datetime) -> datetime:
    return now + APPROVAL_TOKEN_TTL


def button_id(action: ApprovalTokenAction, token: str) -> str:
    """The id a WhatsApp quick-reply button carries (comes back in the inbound `button` event)."""
    return f"{action.value}:{token}"


@dataclass(frozen=True)
class ButtonTap:
    action: ApprovalTokenAction
    token: str


def parse_button(value: str | None) -> ButtonTap | None:
    """`approve:<token>` / `reject:<token>` -> the tap; anything else (step-up has no button,
    free text, a malformed id) -> None."""
    if not value or ":" not in value:
        return None
    action, _, token = value.partition(":")
    if action not in (ApprovalTokenAction.APPROVE.value, ApprovalTokenAction.REJECT.value):
        return None
    if not well_formed(token):
        return None
    return ButtonTap(ApprovalTokenAction(action), token)
