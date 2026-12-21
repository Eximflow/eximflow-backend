"""Helpers shared by the payments services."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.core import clock
from app.core.approval_constants import (
    NEVER_AUTOMATIC,
    ActionType,
    AutomationKey,
    action_spec,
    may_propose,
)
from app.core.constants import Channel
from app.models.party import Contact
from app.models.payments import PaymentSettings
from app.models.tenant import Tenant
from app.services.payments.matching import DEFAULT_CHARGES_CAPS
from app.services.payments_support import (
    add_months,
    local_morning,
    match_settings,
    message_contact,
    pack_for,
    payment_dedupe_key,
    settings_read,
    tenant_today,
)
from tests.packs.no_pack import country_without_a_pack


def _tenant(tz: str, country: str = "IN") -> Tenant:
    return Tenant(name="Synthetic", slug="s", country=country, base_currency="INR", timezone=tz)


def test_tenant_today_uses_the_tenant_zone() -> None:
    with clock.frozen_at(datetime(2026, 12, 1, 20, 0, tzinfo=UTC)):
        assert tenant_today(_tenant("Asia/Kolkata")) == date(2026, 12, 2)
        assert tenant_today(_tenant("America/New_York")) == date(2026, 12, 1)
        assert tenant_today(_tenant("Not/AZone")) == date(2026, 12, 1)
        assert tenant_today(None) == date(2026, 12, 1)


def test_local_morning() -> None:
    at = local_morning(_tenant("Asia/Kolkata"), date(2026, 12, 28))
    assert at == datetime(2026, 12, 28, 3, 30, tzinfo=UTC)


def test_pack_for_tenant_country() -> None:
    assert pack_for(_tenant("UTC", "IN")).code == "IN"
    assert pack_for(_tenant("UTC", country_without_a_pack())).code == "_global"
    assert pack_for(None).code == "_global"


def test_add_months_clamps_month_ends() -> None:
    assert add_months(date(2026, 12, 1), 9) == date(2027, 9, 1)
    assert add_months(date(2026, 5, 31), 9) == date(2027, 2, 28)
    assert add_months(date(2027, 5, 31), 9) == date(2028, 2, 29)
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)


def test_dedupe_key() -> None:
    key = payment_dedupe_key(
        bank_reference=" ft1 ",
        amount=Decimal("10.00"),
        currency="USD",
        value_date=date(2026, 12, 1),
    )
    same = payment_dedupe_key(
        bank_reference="FT1", amount=Decimal("10"), currency="USD", value_date=date(2026, 12, 1)
    )
    assert key == same
    assert key is not None
    assert key.startswith("pay:")
    none = payment_dedupe_key(
        bank_reference=None, amount=Decimal(1), currency="USD", value_date=date(2026, 12, 1)
    )
    assert none is None
    line = payment_dedupe_key(
        bank_reference=None,
        amount=Decimal(1),
        currency="USD",
        value_date=date(2026, 12, 1),
        fallback="stmt:x",
    )
    assert line is not None


def _contact(**kw: object) -> Contact:
    return Contact(id=uuid.uuid4(), party_id=uuid.uuid4(), name="C", **kw)


@pytest.mark.usefixtures("whatsapp_feature_enabled")
def test_message_contact_prefers_the_channel_they_use() -> None:
    wa = _contact(whatsapp="+491701234567", email="a@example.test", preferred_channel="whatsapp")
    assert message_contact([wa]) == (wa, Channel.WHATSAPP)
    mail = _contact(email="a@example.test")
    assert message_contact([mail]) == (mail, Channel.EMAIL)
    only_wa = _contact(whatsapp="+491701234567")
    assert message_contact([_contact(), only_wa]) == (only_wa, Channel.WHATSAPP)
    assert message_contact([_contact()]) is None


def test_settings_defaults_and_custom_caps() -> None:
    row = PaymentSettings(
        tenant_id=uuid.uuid4(),
        charges_tolerance_pct=Decimal(5),
        charges_caps=None,
        auto_apply_min_confidence=Decimal("0.95"),
        reminders_enabled=True,
        reminder_min_gap_days=7,
        version=1,
    )
    assert match_settings(row).charges_tolerance_abs == DEFAULT_CHARGES_CAPS
    row.charges_caps = {"USD": "10"}
    assert match_settings(row).charges_tolerance_abs == {"USD": Decimal(10)}
    assert settings_read(row).charges_caps == {"USD": Decimal(10)}


def test_collections_never_moves_money() -> None:
    """Collections may draft reminders and broker corrections; never money or bank changes."""
    assert may_propose(AutomationKey.COLLECTIONS, ActionType.SEND_PAYMENT_REMINDER)
    assert may_propose(AutomationKey.COLLECTIONS, ActionType.REQUEST_AMENDMENT)
    for action in (ActionType.MOVE_MONEY, ActionType.CHANGE_BANK_DETAILS, ActionType.DELETE_DATA):
        assert not may_propose(AutomationKey.COLLECTIONS, action)
    assert not action_spec(ActionType.SEND_PAYMENT_REMINDER).affects_money
    assert ActionType.GOVERNMENT_FILING in NEVER_AUTOMATIC
