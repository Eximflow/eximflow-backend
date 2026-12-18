"""Owner channel on WhatsApp (#124) with no database: code hashing, masking, quiet hours in the
member's time zone, the service window, preference checks, the per-user code limit, the channel
being off, and which message shape the sender picks."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta

import pytest

from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.core.config import Settings
from app.core.constants import ActorType, AppEnv
from app.core.exceptions import ConfigError, ConflictError, TooManyRequestsError, UnprocessableError
from app.core.owner_whatsapp_constants import (
    ALERT_KIND_FOR,
    LINK_REQUESTS_PER_HOUR,
    OwnerAlertKind,
    OwnerWhatsAppPurpose,
)
from app.core.record_constants import NotificationKind
from app.core.tenancy import TenantContext
from app.db.session import SessionFactory
from app.models.owner_channel import MemberChannelPref, UserChannel
from app.repositories.owner_channel import OwnerChannelRepositories
from app.schemas.owner_channel import WhatsAppLinkCreate, WhatsAppPreferencesUpdate, WhatsAppVerify
from app.services.owner_channel_delivery import OwnerWhatsAppSender, _Item
from app.services.owner_channel_service import (
    OwnerChannelService,
    channel_read,
    code_key,
    hash_code,
    in_service_window,
    mask_address,
    new_code,
    quiet_hold_until,
)

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)  # 15:30 in Kolkata, 14:00 in Dubai


class _ScopeReachedError(Exception):
    pass


@asynccontextmanager
async def _no_db(ctx: TenantContext) -> AsyncIterator[OwnerChannelRepositories]:
    raise _ScopeReachedError
    yield  # pragma: no cover


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _service(port: FakeOwnerWhatsApp | None, limiter: MemoryRateLimiter) -> OwnerChannelService:
    ctx = TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.HUMAN, actor_id=uuid.uuid4())
    return OwnerChannelService(
        ctx,
        uuid.uuid4(),
        uuid.uuid4(),
        _no_db,
        port=port,
        limiter=limiter,
        settings=_settings(app_env=AppEnv.TEST),
    )


def test_masking_keeps_the_country_code_and_last_four() -> None:
    assert mask_address("+919820012345") == "+91******2345"
    assert mask_address("+97150123") == "+97**0123"
    assert "9820012" not in mask_address("+919820012345")


def test_codes_are_six_digits_and_hashed_per_link() -> None:
    codes = {new_code() for _ in range(200)}
    assert all(len(c) == 6 and c.isdigit() for c in codes)
    assert len(codes) > 150
    a, b = uuid.uuid4(), uuid.uuid4()
    key = b"synthetic-key"
    assert hash_code(key, a, "123456") == hash_code(key, a, "123456")
    assert hash_code(key, a, "123456") != hash_code(key, b, "123456")
    assert hash_code(key, a, "123456") != hash_code(b"other", a, "123456")
    assert len(hash_code(key, a, "123456")) == 64
    assert "123456" not in hash_code(key, a, "123456")


def test_the_code_key_is_required_outside_dev_and_test() -> None:
    assert code_key(_settings(app_env=AppEnv.TEST))
    assert code_key(_settings(app_env=AppEnv.PRODUCTION, owner_whatsapp_code_key="k")) == b"k"
    with pytest.raises(ConfigError):
        code_key(_settings(app_env=AppEnv.PRODUCTION))


def test_ac3_quiet_hours_in_the_members_time_zone() -> None:
    # 15:30 in Kolkata is inside 13:00-18:00 there: held until 18:00 IST = 12:30 UTC.
    hold = quiet_hold_until(NOW, start=time(13), end=time(18), zone="Asia/Kolkata")
    assert hold == datetime(2026, 12, 12, 12, 30, tzinfo=UTC)
    # The same window in Dubai (14:00 now) also holds, but until 18:00 GST = 14:00 UTC.
    hold = quiet_hold_until(NOW, start=time(13), end=time(18), zone="Asia/Dubai")
    assert hold == datetime(2026, 12, 12, 14, 0, tzinfo=UTC)
    # Outside the window, or no window: now.
    assert quiet_hold_until(NOW, start=time(20), end=time(8), zone="Asia/Kolkata") is None
    assert quiet_hold_until(NOW, start=None, end=None, zone="Asia/Kolkata") is None
    # Across midnight: 22:00-07:00 in Kolkata at 23:30 IST holds until 07:00 next day.
    late = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)
    assert quiet_hold_until(late, start=time(22), end=time(7), zone="Asia/Kolkata") == datetime(
        2026, 12, 13, 1, 30, tzinfo=UTC
    )
    # No preference zone: the profile zone, then UTC.
    assert quiet_hold_until(
        NOW, start=time(13), end=time(18), zone=None, fallback_zone="Asia/Kolkata"
    ) == datetime(2026, 12, 12, 12, 30, tzinfo=UTC)
    assert quiet_hold_until(NOW, start=time(9), end=time(11), zone="Nowhere/Else") == datetime(
        2026, 12, 12, 11, 0, tzinfo=UTC
    )


def test_the_service_window_is_24_hours_from_the_last_message() -> None:
    assert not in_service_window(None, NOW)
    assert in_service_window(NOW - timedelta(hours=23, minutes=59), NOW)
    assert not in_service_window(NOW - timedelta(hours=24), NOW)


def test_alert_kinds_map_only_to_real_notification_kinds() -> None:
    assert set(ALERT_KIND_FOR) <= {k.value for k in NotificationKind}
    assert ALERT_KIND_FOR["approval_waiting"] is OwnerAlertKind.APPROVAL_WAITING
    assert {k.value for k in OwnerAlertKind} == {
        "approval_waiting",
        "deadline_alert",
        "held_thread",
        "demotion",
        "digest",
    }


def test_channel_read_masks_and_reports_suspension() -> None:
    link = UserChannel(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        channel="whatsapp",
        address="+919820012345",
        verified_at=NOW,
        suspended_until=NOW + timedelta(hours=1),
    )
    pref = MemberChannelPref(kinds=["digest"], quiet_hours_start=time(22), quiet_hours_end=time(7))
    read = channel_read(link, pref, NOW)
    assert read.address_masked == "+91******2345"
    assert (read.verified, read.suspended) == (True, True)
    assert read.prefs.kinds == ["digest"]
    assert channel_read(link, None, NOW + timedelta(hours=2)).suspended is False
    assert channel_read(link, None, NOW).prefs.kinds == []


async def test_linking_is_refused_while_the_channel_is_off() -> None:
    service = _service(None, MemoryRateLimiter())
    with pytest.raises(ConflictError) as raised:
        await service.link(WhatsAppLinkCreate(phone="+919820012345"))
    assert raised.value.details == {"code": "owner_whatsapp_unavailable"}
    with pytest.raises(ConflictError):
        await service.verify(WhatsAppVerify(code="123456"))


async def test_ac1_the_sixth_code_in_an_hour_is_429() -> None:
    service = _service(FakeOwnerWhatsApp(), MemoryRateLimiter())
    for _ in range(LINK_REQUESTS_PER_HOUR):
        with pytest.raises(_ScopeReachedError):
            await service.link(WhatsAppLinkCreate(phone="+919820012345"))
    with pytest.raises(TooManyRequestsError) as raised:
        await service.link(WhatsAppLinkCreate(phone="+919820012345"))
    assert raised.value.details == {"code": "link_code_rate_limited"}


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"kinds": ["approval_waiting", "everything"]}, "kinds"),
        ({"kinds": [], "quiet_hours_start": "22:00"}, "quiet_hours_end"),
        ({"kinds": [], "timezone": "Mars/Olympus"}, "timezone"),
    ],
)
async def test_bad_preferences_are_refused_with_their_field(
    body: dict[str, object], field: str
) -> None:
    service = _service(FakeOwnerWhatsApp(), MemoryRateLimiter())
    with pytest.raises(UnprocessableError) as raised:
        await service.set_preferences(WhatsAppPreferencesUpdate.model_validate(body))
    assert raised.value.details is not None
    assert raised.value.details["code"] == "owner_whatsapp_prefs_invalid"
    assert raised.value.details["field"] == field


def _item(purpose: OwnerWhatsAppPurpose) -> _Item:
    return _Item(
        purpose=purpose,
        user_channel_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        to="+919820012345",
        template="owner_alert" if purpose is OwnerWhatsAppPurpose.ALERT else "link_code",
        params=["Approval waiting", "Send PI-0042"],
        text="EximFlow: Approval waiting",
        alert_kind="approval_waiting",
    )


async def test_the_sender_uses_free_text_only_inside_the_window() -> None:
    fake = FakeOwnerWhatsApp()
    sender = OwnerWhatsAppSender(SessionFactory, fake, language="en")
    await sender._deliver(_item(OwnerWhatsAppPurpose.ALERT), True, "k1")
    await sender._deliver(_item(OwnerWhatsAppPurpose.ALERT), False, "k2")
    await sender._deliver(_item(OwnerWhatsAppPurpose.LINK_CODE), True, "k3")
    assert [(m.text, m.template) for m in fake.sent] == [
        ("EximFlow: Approval waiting", None),
        (None, "owner_alert"),
        (None, "link_code"),
    ]
    assert fake.sent[1].language == "en"
