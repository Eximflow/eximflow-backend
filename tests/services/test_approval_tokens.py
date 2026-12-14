"""One-time approval tokens and phone tiers (#125, ADR 0210 §7): pure, no database."""

from __future__ import annotations

import hmac
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import SecretStr

from app.core.approval_constants import ActionType, RiskFlag
from app.core.config import Settings
from app.core.exceptions import ConfigError
from app.core.owner_channel_constants import APPROVAL_TOKEN_TTL, ApprovalTokenAction
from app.models.owner_channel import ApprovalActionToken
from app.services import approval_tokens as t
from app.services.phone_approval_service import (
    PhoneTier,
    check_token,
    money_text,
    phone_tier,
)

KEY = b"synthetic-approval-token-key"
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def test_tokens_are_random_url_safe_and_32_bytes() -> None:
    a, b = t.new_token(), t.new_token()
    assert a != b
    assert len(a) == 43
    assert t.well_formed(a)
    assert not t.well_formed(a + "=")
    assert not t.well_formed("short")


def test_only_an_hmac_is_stored_and_compare_is_constant_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = t.new_token()
    stored = t.hash_token(KEY, token)
    assert len(stored) == 64
    assert token not in stored
    # Another key gives another hash: a database read alone never yields a usable token.
    assert t.hash_token(b"other-key", token) != stored
    assert t.matches(KEY, token, stored)
    assert not t.matches(KEY, t.new_token(), stored)
    assert not t.matches(KEY, token, "not-hex")
    calls: list[tuple[str, str]] = []
    real = hmac.compare_digest

    def spy(a: str, b: str) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert t.matches(KEY, token, stored)
    assert calls == [(stored, stored)]


def test_the_key_is_required_outside_development_and_test() -> None:
    assert t.token_key(Settings(app_env="test")) == t._DEV_TOKEN_KEY
    configured = Settings(app_env="test", approval_token_key=SecretStr("k1"))
    assert t.token_key(configured) == b"k1"
    with pytest.raises(ConfigError):
        t.token_key(Settings(app_env="production", approval_token_key=None))


def test_expiry_is_fifteen_minutes() -> None:
    assert timedelta(minutes=15) == APPROVAL_TOKEN_TTL
    assert t.expiry(NOW) == NOW + timedelta(minutes=15)


def test_button_ids_round_trip_and_free_text_never_parses() -> None:
    token = t.new_token()
    tap = t.parse_button(t.button_id(ApprovalTokenAction.APPROVE, token))
    assert tap == t.ButtonTap(ApprovalTokenAction.APPROVE, token)
    reject = t.parse_button(t.button_id(ApprovalTokenAction.REJECT, token))
    assert reject is not None
    assert reject.action is ApprovalTokenAction.REJECT
    for value in (None, "", "yes", "approve", "Approve", f"step_up:{token}", "approve:short"):
        assert t.parse_button(value) is None


def _row(**overrides: object) -> ApprovalActionToken:
    token = str(overrides.pop("token"))
    fields: dict[str, object] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "approval_id": uuid.uuid4(),
        "approval_version": 1,
        "membership_id": uuid.uuid4(),
        "action": ApprovalTokenAction.APPROVE.value,
        "token_hash": t.hash_token(KEY, token),
        "expires_at": NOW + timedelta(minutes=15),
        "used_at": None,
    }
    fields.update(overrides)
    return ApprovalActionToken(**fields)


def test_check_token_binding_use_and_expiry() -> None:
    token = t.new_token()
    row = _row(token=token)
    member = row.membership_id

    def check(
        r: ApprovalActionToken | None,
        *,
        token: str = token,
        action: ApprovalTokenAction = ApprovalTokenAction.APPROVE,
        membership_id: uuid.UUID = member,
        now: datetime = NOW,
        approval_id: uuid.UUID | None = None,
    ) -> str | None:
        return check_token(
            r,
            key=KEY,
            token=token,
            action=action,
            membership_id=membership_id,
            now=now,
            approval_id=approval_id,
        )

    assert check(row) is None
    assert check(row, approval_id=row.approval_id) is None
    assert check(None) == "invalid"
    assert check(row, token=t.new_token()) == "invalid"
    # Bound to one member, one action and (when named) one approval.
    assert check(row, membership_id=uuid.uuid4()) == "invalid"
    assert check(row, action=ApprovalTokenAction.REJECT) == "invalid"
    assert check(row, approval_id=uuid.uuid4()) == "invalid"
    # Single use, then expiry.
    assert check(_row(token=token, membership_id=member, used_at=NOW)) == "used"
    assert check(row, now=NOW + timedelta(minutes=15)) == "expired"
    assert check(row, now=NOW + timedelta(minutes=14, seconds=59)) is None


def test_tiers() -> None:
    # C: never on the phone.
    for action in (
        ActionType.CHANGE_BANK_DETAILS,
        ActionType.MOVE_MONEY,
        ActionType.GOVERNMENT_FILING,
        ActionType.DELETE_DATA,
        ActionType.VERIFY_AGENT_ENDPOINT,
        # LC and buyer-commitment decisions: web only (orchestrator decision, #125 review).
        ActionType.ACCEPT_LC_DISCREPANCIES,
        ActionType.SUBMIT_LC_APPLICATION,
        ActionType.ACCEPT_LC_AMENDMENT,
        ActionType.CHANGE_BUYER_COMMITMENT,
    ):
        assert phone_tier(action.value) is PhoneTier.C
        # Whatever the phone limit.
        tier = phone_tier(
            action.value,
            money_amount=Decimal(1),
            money_currency="USD",
            limit_amount=Decimal(1000000),
            limit_currency="USD",
        )
        assert tier is PhoneTier.C
    assert phone_tier("not_an_action") is PhoneTier.C
    # B: money, payment reminders, risk flags, first contact, other decisions.
    assert phone_tier(ActionType.SELECT_FREIGHT_QUOTE.value) is PhoneTier.B
    assert phone_tier(ActionType.SEND_PAYMENT_REMINDER.value) is PhoneTier.B
    assert phone_tier(ActionType.SEND_MESSAGE.value, risk_flags=[RiskFlag.VOICE_ORIGIN]) is (
        PhoneTier.B
    )
    assert phone_tier(ActionType.SEND_MESSAGE.value, first_contact=True) is PhoneTier.B
    assert phone_tier(ActionType.ADOPT_RULE.value) is PhoneTier.B
    # A: messages to known recipients, finalizing a document.
    assert phone_tier(ActionType.SEND_REMINDER.value) is PhoneTier.A
    assert phone_tier(ActionType.SEND_MESSAGE.value) is PhoneTier.A
    assert phone_tier(ActionType.FINALIZE_DOCUMENT.value) is PhoneTier.A


def test_phone_limit() -> None:
    money = {"money_amount": Decimal("500"), "money_currency": "USD"}
    send = ActionType.SEND_MESSAGE.value
    # NULL limit: step-up for any amount.
    assert phone_tier(send, **money) is PhoneTier.B  # type: ignore[arg-type]
    within = {"limit_amount": Decimal("500"), "limit_currency": "USD"}
    assert phone_tier(send, **money, **within) is PhoneTier.A  # type: ignore[arg-type]
    below = {"limit_amount": Decimal("499.99"), "limit_currency": "USD"}
    assert phone_tier(send, **money, **below) is PhoneTier.B  # type: ignore[arg-type]
    other = {"limit_amount": Decimal("10000"), "limit_currency": "EUR"}
    assert phone_tier(send, **money, **other) is PhoneTier.B  # type: ignore[arg-type]
    # Money actions stay step-up whatever the limit.
    quote = ActionType.SELECT_FREIGHT_QUOTE.value
    big = {"limit_amount": Decimal("1000000"), "limit_currency": "USD"}
    assert phone_tier(quote, **money, **big) is PhoneTier.B  # type: ignore[arg-type]


def test_money_text_respects_minor_units() -> None:
    assert money_text(Decimal("1200.5"), "USD") == "USD 1,200.50"
    assert money_text(Decimal("1200"), "JPY") == "JPY 1,200"
    assert money_text(Decimal("1.5"), "KWD") == "KWD 1.500"
    assert money_text(None, None) == "-"
