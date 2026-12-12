"""Erasing a user's linked numbers (#1076, ADR 0210 §7): data minimisation for phone numbers.

`user_channels` is global and the app may not DELETE from it, so erasing means revoking every live
link and blanking it (number, code hash, locale, opt-in); the row stays for the references that
point at it. The future per-user erasure flow calls `erase_user_channels`; the hourly purge blanks
links revoked past the retention window on its own. Nothing here logs or raises with the number.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from app.core import clock
from app.core.logging import get_logger
from app.db.session import SessionMaker, system_session
from app.repositories.owner_channel import UserChannelRepository

log = get_logger("owner_channel")


class OwnerChannelErasure:
    def __init__(self, sessions: SessionMaker) -> None:
        self._sessions = sessions

    async def erase_user_channels(self, user_id: uuid.UUID, *, at: datetime | None = None) -> int:
        """Revoke and blank every link of the user. Idempotent: a second call returns 0."""
        when = at or clock.now()
        async with system_session(self._sessions) as s:
            count = await UserChannelRepository(s).blank_for_user(user_id, when)
        log.info("user_channels_erased", user_id=str(user_id), count=count)
        return count
