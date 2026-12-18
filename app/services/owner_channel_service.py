"""Owner channel on WhatsApp (AI-15, #124, ADR 0210 §7): a member links their own phone with a
one-time code and chooses which alerts they get there, and when not.

- `POST /me/channels/whatsapp {phone}`: at most `LINK_REQUESTS_PER_HOUR` per user (429
  `link_code_rate_limited`); a 6-digit code is queued as the `link_code` template through the
  outbox (hard rule 4); only its HMAC is stored, valid for 10 minutes. A different number than the
  live link revokes the old link; when that one was verified, phone approvals pause for 24 hours
  (`suspended_until`, `PHONE_RELINK_SUSPENSION`).
- `POST .../verify {code}`: 5 attempts per code (then 429 `link_code_attempts_exceeded`); a wrong
  attempt is committed before it is refused. A good code verifies the link, makes this workspace
  the number's active one and opens an empty preference row (nothing is sent until the member
  picks kinds).
- `DELETE`: revokes the live link (rows are never deleted). `PUT .../preferences`: kinds, quiet
  hours and time zone, per membership.

Every operation runs in its own tenant transaction (`OwnerChannelScope`) because a refused code
still has to count. Not an AI feature: none of this calls a model.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.clients.owner_whatsapp.base import OwnerWhatsApp
from app.clients.ratelimit.base import RateLimiter, RateLimiterUnavailableError
from app.core import channel_hold, clock
from app.core.config import Settings
from app.core.constants import AuditAction
from app.core.copy.owner_whatsapp import OWNER_WHATSAPP
from app.core.delivery import quiet_hours_end
from app.core.exceptions import (
    AppError,
    ConfigError,
    ConflictError,
    TooManyRequestsError,
    UnprocessableError,
)
from app.core.owner_channel_constants import PHONE_RELINK_SUSPENSION, UserChannelKind
from app.core.owner_whatsapp_constants import (
    LINK_CODE_DIGITS,
    LINK_CODE_MAX_ATTEMPTS,
    LINK_CODE_TTL,
    LINK_REQUEST_WINDOW_S,
    LINK_REQUESTS_PER_HOUR,
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    SERVICE_WINDOW,
    OwnerAlertKind,
    OwnerTemplate,
    OwnerWhatsAppPurpose,
)
from app.core.tenancy import TenantContext
from app.models.owner_channel import MemberChannelPref, UserChannel
from app.repositories.owner_channel import OwnerChannelRepositories, OwnerChannelScope
from app.schemas.owner_channel import (
    ChannelPrefs,
    ChannelRead,
    WhatsAppLinkCreate,
    WhatsAppLinkStarted,
    WhatsAppPreferencesUpdate,
    WhatsAppVerify,
)

WHATSAPP = UserChannelKind.WHATSAPP.value
EVENT_TYPES = {
    "link_started": "owner_channel.link_started",
    "linked": "owner_channel.linked",
    "unlinked": "owner_channel.unlinked",
    "preferences_set": "owner_channel.preferences_set",
}
# Only for development and test, where no key is configured.
_DEV_CODE_KEY = b"eximflow-dev-owner-whatsapp-code-key"


# ---------------------------------------------------------------- pure helpers


def mask_address(address: str | None) -> str:
    """ "+919820012345" -> "+91******2345": the country code and the last four digits. An erased
    link (#1076) has no number: "" (erased links are revoked and never listed)."""
    if address is None:
        return ""
    if len(address) <= 7:
        return address[:1] + "*" * max(len(address) - 1, 0)
    return address[:3] + "*" * (len(address) - 7) + address[-4:]


def code_key(settings: Settings) -> bytes:
    if settings.owner_whatsapp_code_key is not None:
        return settings.owner_whatsapp_code_key.get_secret_value().encode("utf-8")
    if settings.allows_fakes:
        return _DEV_CODE_KEY
    raise ConfigError("OWNER_WHATSAPP_CODE_KEY is required outside development and test")


def hash_code(key: bytes, user_channel_id: uuid.UUID, code: str) -> str:
    """HMAC-SHA256 hex of the code, bound to the link row (a code for one link never verifies
    another)."""
    return hmac.new(key, f"{user_channel_id}:{code}".encode(), hashlib.sha256).hexdigest()


def new_code() -> str:
    return f"{secrets.randbelow(10**LINK_CODE_DIGITS):0{LINK_CODE_DIGITS}d}"


def known_zone(name: str | None) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def quiet_hold_until(
    now: datetime,
    *,
    start: time | None,
    end: time | None,
    zone: str | None,
    fallback_zone: str | None = None,
) -> datetime | None:
    """When an alert produced at `now` may go: None (now), or the UTC end of the member's quiet
    hours, read in their own time zone (preference, else profile, else UTC)."""
    if start is None or end is None:
        return None
    name = zone if known_zone(zone) else (fallback_zone if known_zone(fallback_zone) else "UTC")
    assert name is not None
    return quiet_hours_end(now, name, start, end)


def in_service_window(last_inbound_at: datetime | None, now: datetime) -> bool:
    """True within 24 hours of the member's last message (free text allowed)."""
    return last_inbound_at is not None and now - last_inbound_at < SERVICE_WINDOW


def channel_read(link: UserChannel, pref: MemberChannelPref | None, now: datetime) -> ChannelRead:
    return ChannelRead(
        channel=UserChannelKind(link.channel),
        address_masked=mask_address(link.address),
        verified=link.verified_at is not None,
        suspended=link.suspended_until is not None and link.suspended_until > now,
        prefs=ChannelPrefs(
            kinds=[str(k) for k in (pref.kinds if pref else [])],
            quiet_hours_start=pref.quiet_hours_start if pref else None,
            quiet_hours_end=pref.quiet_hours_end if pref else None,
            timezone=pref.timezone if pref else None,
        ),
    )


def _problem(cls: type[AppError], code: str, message: str, **extra: object) -> AppError:
    return cls(message, details={"code": code, **extra})


# ---------------------------------------------------------------- service


class OwnerChannelService:
    def __init__(
        self,
        ctx: TenantContext,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
        scope: OwnerChannelScope,
        *,
        port: OwnerWhatsApp | None,
        limiter: RateLimiter,
        settings: Settings,
    ) -> None:
        self._ctx = ctx
        self._user = user_id
        self._membership = membership_id
        self._scope = scope
        self._port = port
        self._limiter = limiter
        self._settings = settings

    # ------------------------------------------------------------ reads

    async def list_channels(self) -> list[ChannelRead]:
        if channel_hold.blocked("whatsapp"):
            return []
        async with self._scope(self._ctx) as r:
            link = await r.user_channels.live_for_user(self._user)
            if link is None:
                return []
            pref = await r.prefs.for_membership(self._membership)
            return [channel_read(link, pref, clock.now())]

    # ------------------------------------------------------------ linking

    def _require_on(self) -> None:
        if self._port is None:
            raise _problem(
                ConflictError, "owner_whatsapp_unavailable", OWNER_WHATSAPP["unavailable"]
            )

    async def _count_request(self) -> None:
        key = f"owner-whatsapp-link:{self._user}"
        try:
            decision = await self._limiter.hit(
                key, limit=LINK_REQUESTS_PER_HOUR, window_s=LINK_REQUEST_WINDOW_S
            )
        except RateLimiterUnavailableError:
            # Fail closed: never urgent, and codes cost money.
            decision = None
        if decision is None or not decision.allowed:
            retry = decision.retry_after_s if decision is not None else LINK_REQUEST_WINDOW_S
            raise TooManyRequestsError(
                OWNER_WHATSAPP["too_many_codes"].format(seconds=max(retry, 1)),
                retry_after_s=retry,
                details={"code": "link_code_rate_limited"},
            )

    async def link(self, data: WhatsAppLinkCreate) -> WhatsAppLinkStarted:
        channel_hold.require_available("whatsapp")
        self._require_on()
        key = code_key(self._settings)
        await self._count_request()
        now = clock.now()
        code = new_code()
        async with self._scope(self._ctx) as r:
            taken = await r.user_channels.verified_by_address(data.phone)
            if taken is not None and taken.user_id != self._user:
                raise _problem(
                    ConflictError, "owner_whatsapp_number_taken", OWNER_WHATSAPP["number_taken"]
                )
            link = await r.user_channels.live_for_user(self._user, lock=True)
            suspend = False
            if link is not None and link.address != data.phone:
                # A number change: the old link stops here; a verified one pauses phone
                # approvals on the new number (ADR 0210 §7).
                suspend = link.verified_at is not None
                link.revoked_at = now
                link.verification_hash = None
                link.verification_expires_at = None
                await r.user_channels.flush()
                await self._audit(r, link, "unlinked", AuditAction.DELETE)
                link = None
            if link is None:
                link = await r.user_channels.add(
                    UserChannel(
                        user_id=self._user,
                        channel=WHATSAPP,
                        address=data.phone,
                        suspended_until=now + PHONE_RELINK_SUSPENSION if suspend else None,
                    )
                )
            link.verification_hash = hash_code(key, link.id, code)
            link.verification_expires_at = now + LINK_CODE_TTL
            link.verification_attempts = 0
            await r.user_channels.flush()
            await r.outbox.enqueue(
                tenant_id=self._ctx.tenant_id,
                kind=OWNER_WHATSAPP_SEND_KIND,
                payload={
                    "purpose": OwnerWhatsAppPurpose.LINK_CODE.value,
                    "user_channel_id": str(link.id),
                    "user_id": str(self._user),
                    "to": link.address,
                    "template": OwnerTemplate.LINK_CODE.value,
                    "params": [code],
                    "summary": OWNER_WHATSAPP["link_started"].format(
                        address=mask_address(link.address)
                    ),
                },
                idempotency_key=f"owner-whatsapp-link:{link.id}:{link.verification_hash[:24]}",
                now=now,
                subject_type=OWNER_WHATSAPP_SUBJECT,
                subject_id=link.id,
            )
            await self._audit(
                r, link, "relinked" if suspend else "link_started", AuditAction.UPDATE
            )
            await self._event(r, link, "link_started")
            return WhatsAppLinkStarted(expires_at=link.verification_expires_at)

    async def verify(self, data: WhatsAppVerify) -> ChannelRead:
        channel_hold.require_available("whatsapp")
        self._require_on()
        key = code_key(self._settings)
        now = clock.now()
        error: AppError | None = None
        result: ChannelRead | None = None
        async with self._scope(self._ctx) as r:
            link = await r.user_channels.live_for_user(self._user, lock=True)
            if link is None or link.verification_hash is None:
                error = _problem(
                    UnprocessableError,
                    "link_code_invalid",
                    OWNER_WHATSAPP["no_code"],
                    attempts_left=0,
                )
            elif link.verification_attempts >= LINK_CODE_MAX_ATTEMPTS:
                error = TooManyRequestsError(
                    OWNER_WHATSAPP["too_many_attempts"],
                    retry_after_s=60,
                    details={"code": "link_code_attempts_exceeded"},
                )
            elif link.verification_expires_at is None or link.verification_expires_at <= now:
                link.verification_hash = None
                link.verification_expires_at = None
                error = _problem(
                    UnprocessableError, "link_code_expired", OWNER_WHATSAPP["code_expired"]
                )
            elif not hmac.compare_digest(
                link.verification_hash, hash_code(key, link.id, data.code.strip())
            ):
                link.verification_attempts += 1
                error = _problem(
                    UnprocessableError,
                    "link_code_invalid",
                    OWNER_WHATSAPP["code_invalid"],
                    attempts_left=max(LINK_CODE_MAX_ATTEMPTS - link.verification_attempts, 0),
                )
            else:
                taken = (
                    await r.user_channels.verified_by_address(link.address)
                    if link.address is not None
                    else None
                )
                if taken is not None and taken.id != link.id:
                    error = _problem(
                        ConflictError,
                        "owner_whatsapp_number_taken",
                        OWNER_WHATSAPP["number_taken"],
                    )
                else:
                    link.verified_at = link.verified_at or now
                    link.opted_in_at = link.opted_in_at or now
                    link.verification_hash = None
                    link.verification_expires_at = None
                    link.verification_attempts = 0
                    link.active_tenant_id = self._ctx.tenant_id
                    pref = await r.prefs.for_membership(self._membership, lock=True)
                    if pref is None:
                        pref = await r.prefs.add(
                            MemberChannelPref(
                                tenant_id=self._ctx.tenant_id,
                                membership_id=self._membership,
                                channel=WHATSAPP,
                                kinds=[],
                            )
                        )
                    await r.user_channels.flush()
                    await self._audit(r, link, "linked", AuditAction.UPDATE)
                    await self._event(r, link, "linked")
                    result = channel_read(link, pref, now)
            await r.user_channels.flush()
        if error is not None:
            raise error
        assert result is not None
        return result

    async def unlink(self) -> None:
        async with self._scope(self._ctx) as r:
            link = await r.user_channels.live_for_user(self._user, lock=True)
            if link is None:
                return
            link.revoked_at = clock.now()
            link.verification_hash = None
            link.verification_expires_at = None
            await r.user_channels.flush()
            await self._audit(r, link, "unlinked", AuditAction.DELETE)
            await self._event(r, link, "unlinked")

    # ------------------------------------------------------------ preferences

    def _check_prefs(self, data: WhatsAppPreferencesUpdate) -> list[str]:
        allowed = {k.value for k in OwnerAlertKind}
        for kind in data.kinds:
            if kind not in allowed:
                raise _problem(
                    UnprocessableError,
                    "owner_whatsapp_prefs_invalid",
                    OWNER_WHATSAPP["kind_unknown"].format(kind=kind[:40]),
                    field="kinds",
                )
        if (data.quiet_hours_start is None) != (data.quiet_hours_end is None):
            raise _problem(
                UnprocessableError,
                "owner_whatsapp_prefs_invalid",
                OWNER_WHATSAPP["quiet_hours_pair"],
                field="quiet_hours_end",
            )
        if data.timezone is not None and not known_zone(data.timezone):
            raise _problem(
                UnprocessableError,
                "owner_whatsapp_prefs_invalid",
                OWNER_WHATSAPP["timezone_unknown"],
                field="timezone",
            )
        return list(dict.fromkeys(data.kinds))

    async def set_preferences(self, data: WhatsAppPreferencesUpdate) -> ChannelRead:
        channel_hold.require_available("whatsapp")
        kinds = self._check_prefs(data)
        async with self._scope(self._ctx) as r:
            link = await r.user_channels.live_for_user(self._user)
            if link is None or link.verified_at is None:
                raise _problem(
                    ConflictError, "owner_whatsapp_not_linked", OWNER_WHATSAPP["not_linked"]
                )
            pref = await r.prefs.for_membership(self._membership, lock=True)
            before = list(pref.kinds) if pref else []
            if pref is None:
                pref = await r.prefs.add(
                    MemberChannelPref(
                        tenant_id=self._ctx.tenant_id,
                        membership_id=self._membership,
                        channel=WHATSAPP,
                        kinds=kinds,
                    )
                )
            pref.kinds = kinds
            pref.quiet_hours_start = data.quiet_hours_start
            pref.quiet_hours_end = data.quiet_hours_end
            pref.timezone = data.timezone
            await r.prefs.flush()
            await r.audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type="member_channel_pref",
                subject_id=pref.id,
                summary=OWNER_WHATSAPP["preferences_set"],
                changes={"kinds": {"from": before, "to": kinds}},
            )
            await self._event(r, link, "preferences_set")
            return channel_read(link, pref, clock.now())

    # ------------------------------------------------------------ audit

    async def _audit(
        self, r: OwnerChannelRepositories, link: UserChannel, what: str, action: AuditAction
    ) -> None:
        await r.audit.record(
            self._ctx,
            action=action,
            subject_type=OWNER_WHATSAPP_SUBJECT,
            subject_id=link.id,
            summary=OWNER_WHATSAPP[what].format(address=mask_address(link.address)),
            changes={"address": {"from": None, "to": mask_address(link.address)}},
        )

    async def _event(self, r: OwnerChannelRepositories, link: UserChannel, what: str) -> None:
        await r.events.append(
            self._ctx,
            type=EVENT_TYPES[what],
            subject_type=OWNER_WHATSAPP_SUBJECT,
            subject_id=link.id,
            payload={
                "channel": link.channel,
                "address_masked": mask_address(link.address),
                "audience_user_ids": [str(self._user)],
            },
        )
